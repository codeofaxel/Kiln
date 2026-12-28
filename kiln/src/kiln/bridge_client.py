"""Web->printer bridge: dial OUT to Kiln's relay so the web can drive this engine.

Opt-in. When the user enables web control, this holds a websocket to
``api.kiln3d.com`` and runs relay-safe tool calls (printer status,
slice-and-print, monitor, pause/cancel) locally against THIS machine's
printers — the very same tools the MCP path already runs. The browser never
reaches the local network; it talks only to ``api.kiln3d.com``, which forwards
to this held-open socket (tenant-matched, server-side). No printer tech is
reinvented here — this is transport + local execution of existing tools.

The bridge dials out: it opens no inbound port and needs no firewall change.
Auth is the user's sign-in; the relay server enforces tenant isolation + its
own list of the tools it relays, so a call can only ever reach its own
account's machine.

This computer does not take the server's word for which tools may run: it
keeps its own list (:data:`BRIDGE_ARGUMENTS`, each tool with the only
arguments it may carry), and refuses everything else before any work starts,
whatever a relayed frame names.  Raw G-code, temperatures, fans, safety
limits, firmware, the credential vault, the install itself and the consent
settings are not on it, so they never run over the bridge.  The relay server
reads this same list.

The core (:func:`handle_relay_request`) is pure and injected with its tool caller
+ artifact fetcher, so it is unit-tested without a socket, the cloud, or a
printer. The network loop wires the real dependencies.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from kiln import plate_yes, print_asked_from
from kiln.api_device import CLIENT_VERSION_HEADER, client_headers
from kiln.cli_command import kiln_command
from kiln.outbound_guard import scrub_relayed
from kiln.plain_words import detail_field, detail_of, said, sentence
from kiln.served_answer import read_refusal
from kiln.web_trust import certificate_refusal, certificate_words, socket_tls, web_context

logger = logging.getLogger(__name__)

_DEFAULT_RELAY_URL = "wss://api.kiln3d.com/api/bridge/connect"
_DEFAULT_API_URL = "https://api.kiln3d.com"

# Liveness the running bridge advertises to a small JSON file, so
# ``kiln bridge status`` can tell "on and connected" from "on but reconnecting"
# from "off" WITHOUT opening its own socket.  Written best-effort by whichever
# process runs the loop (a manual ``start`` or the login service).
_STATE_FILE = "~/.kiln/bridge.state"

#: Consecutive handshake refusals before the session is checked with the
#: server.  One refusal can be the relay mid-restart; two in a row, on a
#: token the clock calls valid, is the case the clock cannot judge.
SUSTAINED_REFUSALS = 2

#: How long a signed-out bridge waits between attempts.  Minutes, not
#: seconds: the relay refuses the same credential every time, and what ends
#: the wait is a person running ``kiln signin``, which writes a fresh token
#: file the next attempt picks up on its own.
SIGNED_OUT_RETRY_S = 300.0

#: How often a connected bridge looks at the printers saved on this computer,
#: so one saved from another program is announced without a restart.
SAVED_PRINTERS_CHECK_S = 15.0

#: The session states a server-side probe can END on: the server answered.
#: ``degraded`` is the server NOT answering (a proxy 502, a 429, a network
#: blip, a refresh backoff) and is never a verdict about the session.
PROBE_VERDICTS = frozenset({"refreshed", "live", "needs_signin", "signed_out"})

# Injected dependency shapes.
ToolCaller = Callable[[str, dict], Any]          # (tool_name, args) -> result
ArtifactFetcher = Callable[[str], str]           # cloud token -> local file path


#: Every tool this computer runs for a relayed call, with the only arguments
#: each may carry.  Everything the web app and the AI apps reach through the
#: bridge, and nothing more: status and camera reads, the tray and spool
#: reads, slice-and-print, watching a print, pause / resume / cancel
#: (stopping is always the safe direction), the printer-record writes the
#: web's own buttons make, and finding a model file by its name.  A tool or argument not named here is refused on
#: this computer even when the server names it, before anything is fetched or
#: run.  Nothing here sets a temperature or fan, moves the head, sends raw
#: G-code, changes a safety limit or firmware, reads a stored secret,
#: upgrades or restarts Kiln, registers a printer, or changes consent
#: settings; no argument here names a file on this computer, skips a check,
#: holds a heater on or forces a resume.  Adding to it is a security review,
#: pinned by ``kiln/tests/test_bridge_runs_only_its_own_list.py``.
#: The relayed call that is not a tool: showing a handed code is the
#: bridge's own (:func:`show_code`), so nothing but a relayed call reaches
#: it.  Listed in :data:`BRIDGE_OWN_ARGUMENTS`.
SHOW_CODE = "show_print_code"
#: The call that slices a print and asks the person about its plate.
SLICE_AND_ASK = "slice_and_ask"

BRIDGE_ARGUMENTS: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        # Reading the printers and what is loaded in them.
        "printer_status": frozenset({"printer_name", "detail"}),
        "printer_snapshot": frozenset({"printer_name"}),
        "fleet_status": frozenset(),
        "queue_summary": frozenset(),
        "ams_status": frozenset(),
        "list_spools": frozenset(),
        # Watching a print.
        "monitor_print": frozenset({"printer_name", "include_snapshot"}),
        # A print of a saved make, fetched by its token (the only file a
        # relayed call can print), and the yes it rests on.
        "slice_and_print": frozenset(
            {
                "cloud_artifact_token",
                "print_authority",
                "printer_name",
                "material",
                "hardware",
                "color",
                "version_id",
                "design_id",
                "branch_id",
                "account_sync_id",
                # The person's own choice not to keep this one print.
                "keep_record",
            }
        ),
        # Stopping, and resuming what was paused.
        "pause_print": frozenset({"printer_name"}),
        "resume_print": frozenset({"printer_name"}),
        "cancel_print": frozenset({"printer_name"}),
        "cancel_queued_job": frozenset({"job_id"}),
        # The printer's own record on this computer: the web's rename button,
        # its model picker, and the bed of a printer outside the catalog, whose
        # first print waits for it.  Such a bed is taken with its source and the
        # person's yes, and no call here changes or puts aside a size on record
        # (:func:`bridge_refusal`, :func:`_model_change_kept_here`).
        "rename_printer": frozenset({"printer_name", "new_name"}),
        "set_printer_model": frozenset({
            "printer_model", "printer_name", "replace", "bed_mm", "bed_source", "bed_confirmed",
        }),
        # The file the printer is printing, for the web's live layer view.
        "publish_print_twin": frozenset({"printer_name"}),
        # A model file of the person's own, found here by its name, and the
        # one they pick sent to their own account (kiln.found_models).  The
        # folder is one of three named ones and the pick is a handle this
        # computer gave: neither is a path.  The file is sent only once this
        # computer has read, from the account itself, the person's approval
        # to print it on the printer named.
        "find_model_file": frozenset({"name", "folder", "pick", "printer_name"}),
    }
)

#: The tools :data:`BRIDGE_ARGUMENTS` lets a relayed call run.
BRIDGE_TOOLS: frozenset[str] = frozenset(BRIDGE_ARGUMENTS)
#: Calls that are the bridge's own work and not a tool, each with the only
#: arguments it may carry.  Kept apart from :data:`BRIDGE_ARGUMENTS`, which
#: names tools the web or an app may ask for: these are sent by Kiln's
#: servers alone.  A code to show on this computer's screen, for a print
#: waiting on the person's account, is display only: this computer does not
#: check it, no reply carries it, and it starts nothing.  No argument is put
#: on the banner as words: the part's size arrives as three numbers
#: (``size_mm``), which this computer words.  The question about a sliced
#: plate (:mod:`kiln.plate_yes`) slices and asks the person, and starts nothing.
BRIDGE_OWN_ARGUMENTS: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        "show_print_code": frozenset({"ask", "code", "printer_name", "size_mm"}),
        "slice_and_ask": frozenset({
            "cloud_artifact_token", "pick", "printer_name", "material", "hardware", "color", "soft_nozzle_confirmed",
            "mixed_nozzle_experiment", "filament_map", "asked_by", "name", "version_id", "design_id",
            "branch_id",
        }),
    }
)

#: The code a refused relayed call carries back to the server, for a tool or
#: an argument off the list; a refused argument also names it (``argument``).
BRIDGE_REFUSED_CODE = "BRIDGE_TOOL_REFUSED"


def bridge_refusal(tool: str, args: Any) -> dict | None:
    """The error block for a relayed call this computer will not run, or
    ``None`` when it will.  Judged on the call as it arrived, before the
    bridge fetches anything or fills any argument itself."""
    allowed = BRIDGE_ARGUMENTS.get(tool)
    if allowed is None:
        allowed = BRIDGE_OWN_ARGUMENTS.get(tool)
    if allowed is None:
        return {
            "message": (
                f"Kiln on this computer does not run {tool[:64] or 'that tool'} for a request from the "
                "web or an app. Run it on this computer if you meant to."
            ),
            "tool": tool,
            "code": BRIDGE_REFUSED_CODE,
        }
    if not isinstance(args, dict):
        return {
            "message": f"The request for {tool} did not arrive as named arguments. Nothing was run.",
            "tool": tool,
            "code": BRIDGE_REFUSED_CODE,
            "argument": "",
        }
    extra = sorted(str(name) for name in args if name not in allowed)
    if extra:
        return {
            "message": (
                f"Kiln on this computer does not take {extra[0][:64]} for {tool} from the web or an app; "
                "it is given only on this computer. Nothing was run."
            ),
            "tool": tool,
            "code": BRIDGE_REFUSED_CODE,
            "argument": extra[0],
        }
    if args.get("bed_mm") is not None and args.get("replace"):
        return {
            "message": (
                "Kiln on this computer does not let the web or an app replace a bed size it has on record; "
                "that is changed only on this computer. Nothing was run."
            ),
            "tool": tool,
            "code": BRIDGE_REFUSED_CODE,
            "argument": "replace",
        }
    return None


#: The code of a change to a printer's model or bed taken only on this computer.
ONLY_ON_THIS_COMPUTER = "ONLY_ON_THIS_COMPUTER"


def _model_change_kept_here(args: Mapping[str, Any]) -> dict[str, Any] | None:
    """The refusal of a relayed ``set_printer_model`` that would put aside, or
    choose, a bed size this computer is the one to know; ``None`` when it may
    run.  Another model takes the size on record with it, so one is taken from
    away only when the catalog holds its bed; and which of its maker's sizes a
    printer was built in is read from the printer, or said here."""
    from kiln.printer_profile_ids import resolve_declared_model
    from kiln.printers.bed_fit import kit_beds

    row = resolve_declared_model(str(args.get("printer_model") or ""))[0]
    if args.get("replace") and row is None:
        said = (
            "The Kiln on the computer connected to this printer doesn't have that model in its catalog, so nothing "
            "was changed. Update Kiln on that computer, then choose the model again."
        )
    elif args.get("bed_mm") is not None and row is not None and kit_beds(row):
        said = (
            "This printer is built in several sizes, and which one it is gets set on the computer connected to it. "
            "Nothing was changed."
        )
    else:
        return None
    return {"success": False, "applied": False, "code": ONLY_ON_THIS_COMPUTER, "error": said}


def handle_relay_request(
    req: dict,
    *,
    call_tool: ToolCaller,
    fetch_artifact: ArtifactFetcher,
) -> dict:
    """Execute one relayed tool call locally and build the wire response.

    Pure: every side effect goes through the two injected callables, so the
    routing/print-resolution logic is testable in isolation. Never raises — a
    failure becomes ``{"ok": False, "error": ...}`` so one bad call can't drop
    the socket for every other in-flight call.

    Print path: the web can't hand us a local file, so a ``slice_and_print``
    carrying a ``cloud_artifact_token`` is resolved HERE — fetch the geometry
    from the cloud to a temp file, then run the normal ``slice_and_print`` on it.
    A print naming no saved make, or one Kiln's servers did not hand over, is
    answered as the print's own refusal, with a code, before the tool runs.
    Every other tool is a straight passthrough.

    The yes: a relayed start may carry ``print_authority`` — the record the
    hosted server made when a person pressed Approve for these bytes on this
    printer, or the delegation an agent is printing under.  The local gate
    needs a person's yes and never takes one from an argument, so the block
    is taken OUT of the args here and turned into the consent for this one
    call (see :func:`_consent_from_authority`), and only after the bytes
    that arrived hash to the bytes that were approved.  Bytes that differ
    are refused before any tool runs: a consent by file name would let a
    re-generated model print under the old approval.  The person's own
    approval of a print may also carry their word to print it anyway or
    their yes to nozzles of different sizes; those become the slice's
    keywords here (:func:`owner_words`), and never arrive as arguments.
    It may carry their answer that the bed is empty too, recorded here
    before the tool runs (:func:`take_bed_answer`).

    A print that needs a yes to its sliced plate goes through
    :mod:`kiln.plate_yes`, when the servers know such a yes; from any other
    server it runs, and is refused, as every other print is.

    The list: a tool outside :data:`BRIDGE_ARGUMENTS`, or an argument its
    entry does not name, is refused here before anything else runs (no fetch,
    no consent, no tool), with :data:`BRIDGE_REFUSED_CODE` so the server knows
    this computer said no.

    Who asked: the servers' record may name the AI app the print was asked
    for in, or say it was started on Kiln's own page
    (:func:`kiln.print_asked_from.relayed`).  The print keeps that word, and
    names nobody when the record does not, never this process.
    """
    request_id = req.get("request_id")
    tool = str(req.get("tool_name") or "")
    raw_args = req.get("args")
    refusal = bridge_refusal(tool, {} if raw_args is None else raw_args)
    if refusal is not None:
        logger.warning("bridge: refused a relayed %r call: %s", tool[:64], refusal["message"])
        return {"request_id": request_id, "ok": False, "error": refusal}
    args = dict(raw_args or {})
    reset = asking = None
    ran = False
    try:
        token = args.pop("cloud_artifact_token", None)
        authority = args.pop("print_authority", None)
        asking = print_asked_from.begin(print_asked_from.relayed(authority))
        if tool == "set_printer_model" and (kept := _model_change_kept_here(args)) is not None:
            return {"request_id": request_id, "ok": True, "result": kept}
        if tool == "slice_and_print" and not token:
            # The only file a relayed print can name is a saved make.
            return {"request_id": request_id, "ok": True, "result": _print_refusal(
                NO_MAKE_TO_PRINT_CODE,
                "This print request named no saved make, so there was nothing to print. "
                "Choose the make again and press Print. Nothing was sent to the printer.",
            )}
        if tool == SLICE_AND_ASK:
            ran = True
            return {"request_id": request_id, "ok": True, "result": scrub_relayed(
                _slice_and_ask(token, args, call_tool=call_tool, fetch_artifact=fetch_artifact),
            )}
        if tool == "slice_and_print":
            try:
                args["input_path"] = fetch_artifact(str(token))
            except MakeNotHandedOver as refused:
                return {"request_id": request_id, "ok": True, "result": scrub_relayed(refused.result())}
        if authority:
            consent = _consent_from_authority(
                authority, file_name=str(args.get("input_path") or args.get("model_path") or ""),
                printer_name=args.get("printer_name"),
            )
            if consent is not None:
                from kiln.print_consent import set_consent

                reset = set_consent(consent)
            if tool == "slice_and_print":
                args.update(owner_words(authority))
                if consent is not None and plate_yes.understood(authority):
                    ran = True
                    answer = plate_yes.relayed_print(
                        authority, consent, args, run=lambda again: call_tool(tool, again),
                    )
                    if answer is not None:
                        return {"request_id": request_id, "ok": True, "result": scrub_relayed(answer)}
                if consent is not None:
                    take_bed_answer(consent, authority, args.get("printer_name"))
        ran = True
        if tool == SHOW_CODE:
            result = show_code(args)
        elif tool == "slice_and_print" and reset is not None:
            with plate_yes.stopping_colors(authority, args):
                result = call_tool(tool, args)
        else:
            result = call_tool(tool, args)
        # The answer leaves this computer here, whichever tool gave it.
        return {"request_id": request_id, "ok": True, "result": scrub_relayed(result)}
    except Exception as exc:  # deliberately broad — one call must not kill the ws
        logger.info("relay tool %r failed: %s", tool, exc)
        return {"request_id": request_id, "ok": False, "error": relayed_failure(exc, tool, ran=ran)}
    finally:
        if asking is not None:
            print_asked_from.end(asking)
        if reset is not None:
            from kiln.print_consent import reset_consent

            reset_consent(reset)


def _slice_and_ask(
    token: Any, args: dict[str, Any], *, call_tool: ToolCaller, fetch_artifact: ArtifactFetcher,
) -> dict[str, Any]:
    """Slice one model, a saved make or a file the person picked here, and ask
    them about its plate (:func:`kiln.plate_yes.slice_and_ask`)."""
    from kiln import found_models
    from kiln.print_consent import display_name

    pick, asked_by = args.pop("pick", None), str(args.pop("asked_by", None) or "")
    # A download has a name of Kiln's own, so the servers say what it is called.
    name = plate_yes.title_of(args.pop("name", None))
    if bool(pick) == bool(token):
        return _print_refusal(
            NO_MAKE_TO_PRINT_CODE,
            "This print request named no saved make, so there was nothing to print. "
            "Choose the make again and press Print. Nothing was sent to the printer.",
        )
    if not plate_yes.may_ask_on(args.get("printer_name")):
        return {"success": True, "plate_ask": "not_needed"}
    if pick:
        found = found_models._held(str(pick))
        if found is None:
            return _print_refusal(found_models.PICK_NOT_FOUND_CODE, found_models.PICK_NOT_FOUND)
        args["input_path"], name = found.path, display_name(found.name)
    else:
        try:
            args["input_path"] = fetch_artifact(str(token))
        except MakeNotHandedOver as refused:
            return refused.result()
    said = {key: value for key, value in args.items() if value is not None}
    answer = plate_yes.slice_and_ask(said, name=name, asked_by=asked_by, run=lambda again: call_tool("slice_and_print", again))
    ends = (answer.get("pending") or {}).get("expires_at")
    if pick and isinstance(ends, (int, float)):
        found_models.keep_open(str(pick), ends + ASK_LIFETIME_S)
    return answer


#: The shape of a waiting ask's id.
_ASK_ID_SHAPE = re.compile(r"[A-Za-z0-9_-]{1,80}")
#: The answer for an ask or a printer that is not this computer's.
NO_ASK_HERE_CODE = "NO_ASK_HERE"


def show_code(args: dict[str, Any]) -> dict[str, Any]:
    """Show the handed ``code`` on this computer's screen for the waiting
    ask ``ask``, on ``printer_name``, which must be one of this computer's.
    Nothing handed over is put on the banner as words: the part is named by
    its size, ``size_mm`` (three lengths in millimeters, worded here; with
    none, no code is shown), and the printer the way its owner names it.
    The reply says whether a code is on the screen (``code_shown``) and
    never carries it."""
    from kiln import screen_code
    from kiln import server as _server
    from kiln.runtime_env import is_hosted_multitenant

    ask = str(args.get("ask") or "").strip()
    printer = str(args.get("printer_name") or "").strip()
    known = False
    if _ASK_ID_SHAPE.fullmatch(ask) and printer and not is_hosted_multitenant():
        try:
            known = printer in _server._get_registry()
        except Exception:  # noqa: BLE001 -- a printer that cannot be looked up is not one of this computer's
            known = False
    if not known:
        return {"success": False, "error": {
            "code": NO_ASK_HERE_CODE,
            "message": "No print is waiting for a code on this computer.",
        }}
    shown = screen_code.show_handed_code(
        code=str(args.get("code") or ""), ask=ask, size_mm=args.get("size_mm"), printer_name=printer,
        printer_label=_server._printer_label_for_a_person(printer), host="an AI app",
    )
    outcome = shown.get("outcome")
    reply: dict[str, Any] = {"success": True, "code_shown": outcome}
    if outcome == screen_code.SHOWN:
        reply["may_go_unseen"] = bool(screen_code.may_go_unseen())
    elif outcome == screen_code.COOLDOWN:
        reply["seconds_left"] = int(shown.get("seconds_left") or 60)
    return reply


#: The code a relayed print that names no saved make is answered with.
NO_MAKE_TO_PRINT_CODE = "NO_MAKE_TO_PRINT"
#: The code for a saved make Kiln's servers do not hold for the account.
MAKE_NOT_FOUND_CODE = "NOT_FOUND"
#: The code for a sign-in Kiln's servers did not accept (``kiln.served_answer``'s).
SIGN_IN_REFUSED_CODE = "KILN_AUTH_REJECTED"
#: The code for any other refusal that names no code of its own.
MAKE_UNAVAILABLE_CODE = "MAKE_UNAVAILABLE"
_CODE_SHAPE = re.compile(r"[A-Z][A-Z0-9_]{2,63}")
#: The most of a refusal's body read to find its words.
_REFUSAL_BODY_MAX = 64 * 1024


def _print_refusal(code: str, message: str, *, retryable: bool = False, detail: str = "") -> dict[str, Any]:
    """A relayed print's refusal from this computer, before the print tool
    ran, in the shape the print's own refusals take."""
    error: dict[str, Any] = {"code": code, "message": message, "retryable": retryable}
    if detail:
        error["detail"] = detail
    return {"success": False, "error": error}


class MakeNotHandedOver(Exception):
    """Kiln's servers did not hand over the saved make a relayed print
    names.  The message is the sentence a person reads; ``code`` and
    ``retryable`` follow the servers' answer."""

    def __init__(self, message: str, *, code: str, retryable: bool = False, detail: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.detail = detail

    def result(self) -> dict[str, Any]:
        """The print's refusal for this answer."""
        return _print_refusal(self.code, str(self), retryable=self.retryable, detail=self.detail)


def make_not_handed_over(status: int, body: bytes | None) -> MakeNotHandedOver:
    """What a refusal to hand over a saved make means for the person: the
    servers' own words, or Kiln's standard words for their code, and a stable
    code; never the status line."""
    try:
        answer = json.loads(body.decode("utf-8")) if body else {}
    except (ValueError, UnicodeDecodeError):
        answer = {}
    refusal = read_refusal(answer)
    own = refusal.code.upper()
    if status == 401:
        code = SIGN_IN_REFUSED_CODE
        default = (
            "Kiln's servers didn't accept this computer's sign-in. "
            f"Run `{kiln_command('signin')}` on it, then print again."
        )
    elif status == 404:
        code = MAKE_NOT_FOUND_CODE
        default = "That saved make isn't on your Kiln account any more. Make or save it again, then print."
    else:
        code = own if _CODE_SHAPE.fullmatch(own) else MAKE_UNAVAILABLE_CODE
        default = "Kiln's servers didn't hand over the saved make just now. Try again in a minute."
    retryable = (isinstance(answer, dict) and answer.get("retryable") is True) or status == 429 or status >= 500
    return MakeNotHandedOver(
        "Kiln on your computer couldn't download the saved make for this print. "
        f"{refusal.words(default)} Nothing was sent to the printer.",
        code=code, retryable=retryable, detail=f"the download answered {status}",
    )


#: The endings a downloaded saved make may be kept under, so the slicer
#: reads it as the kind of file it is.
_MAKE_ENDINGS = frozenset({"stl", "3mf", "obj", "step", "stp"})
_DISPOSITION_NAME = re.compile(r'filename="?([^";]+)"?', re.IGNORECASE)


def make_ending(first_bytes: bytes, disposition: str | None) -> str:
    """The ending a downloaded saved make is kept under: what its bytes say
    (a 3MF is a zip; a STEP opens with its standard's name), else the ending
    of the name the servers sent when it is a kind of make, else ``stl``.
    Only an ending from that list is taken from the answer, never a name."""
    if first_bytes.startswith(b"PK\x03\x04"):
        return "3mf"
    if first_bytes.lstrip()[:12].upper() == b"ISO-10303-21":
        return "step"
    named = _DISPOSITION_NAME.search(disposition or "")
    ending = named.group(1).rsplit(".", 1)[-1].strip().lower() if named and "." in named.group(1) else ""
    return ending if ending in _MAKE_ENDINGS else "stl"


#: The shape of ``kind`` in a relayed failure: an identifier from Kiln's code,
#: never text a person, a file or a printer named.
_KIND_SHAPE = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,47}")
#: ``kind`` when what failed has no name of that shape.
UNKNOWN_KIND = "unknown"


def relayed_kind(exc: BaseException) -> str:
    """The name of what failed, for Kiln's servers to count: the code Kiln's
    own failure names for itself (:func:`kiln.failure_kind.named_code`), else
    the failure's class name, else :data:`UNKNOWN_KIND`."""
    from kiln.failure_kind import named_code

    for name in (named_code(exc), type(exc).__name__):
        if isinstance(name, str) and _KIND_SHAPE.fullmatch(name):
            return name
    return UNKNOWN_KIND


def relayed_failure(exc: BaseException, tool: str, *, ran: bool) -> dict[str, str]:
    """The error block for a relayed call that failed on this computer.

    ``message`` is the sentence a person reads: a failure's own plain words
    as written, or, for Python's own failures, what went wrong in everyday
    words.  *ran* says whether the tool itself was started; before it,
    nothing reached a printer and the sentence says so, and after it a print
    may have started, so a print's sentence says where to look.  ``detail``
    is the technical text, ``kind`` the name of what failed
    (:func:`relayed_kind`) and ``tool`` the tool asked for.  Every piece of
    text leaves through :func:`scrub_relayed`.  Never raises.
    """
    try:
        if not detail_field(exc):
            message = sentence(exc)
        elif not ran:
            message = (
                f"Kiln on your computer stopped before running this request: {said(exc)}. "
                "Nothing was sent to the printer."
            )
        elif tool == "slice_and_print":
            message = (
                f"Kiln on your computer couldn't finish this print: {said(exc)}. "
                "Look at the printer to see whether it started."
            )
        else:
            message = f"Kiln on your computer couldn't finish this request: {said(exc)}."
        own = getattr(exc, "detail", None)
        detail = own if isinstance(own, str) and own.strip() else detail_of(exc)
        return {
            "message": scrub_relayed(message),
            "detail": scrub_relayed(detail),
            "kind": relayed_kind(exc),
            "tool": tool,
        }
    except Exception:  # noqa: BLE001 -- the call is answered whatever went wrong here
        logger.debug("bridge: a relayed failure could not be worded", exc_info=True)
        return {
            "message": "Kiln on your computer couldn't finish this request.",
            "kind": UNKNOWN_KIND,
            "tool": tool,
        }


class ToolsUnavailable(RuntimeError):
    """This computer's printer tools could not be loaded, so no relayed call
    runs.  The message is the sentence a person reads; ``detail`` is the
    failure that stopped the tools loading."""

    def __init__(self, cause: BaseException | None) -> None:
        super().__init__(
            f"Kiln on this computer couldn't load its printer tools. Run `{kiln_command('doctor')}` on that computer."
        )
        self.detail = detail_of(cause)


def owner_words(block: Any) -> dict[str, Any]:
    """The slice keywords a relayed print's authority block carries for the
    person who approved it: the word to print anyway an abrasive filament
    through a nozzle that is not wear-resistant (``soft_nozzle_confirmed``)
    and the yes to nozzles of different sizes for this print
    (``mixed_nozzle_experiment``), as :func:`kiln.slicer.owner_asks` passes
    them.  Only on the person's own approval of this one print, said by that
    person; an agent printing under it, a delegation, or anything else
    carries neither, and the slice refuses as it would have."""
    if not isinstance(block, dict) or str(block.get("kind") or "") != "approval":
        return {}
    grantor = str(block.get("grantor") or "")
    if not grantor or str(block.get("said_go_by") or grantor) != grantor:
        return {}
    from kiln.slicer import owner_asks

    return owner_asks(
        block.get("soft_nozzle_confirmed") is True, None, block.get("mixed_nozzle_experiment") is True,
    )


#: The key of the question about the bed a relayed answer carries, and of the
#: same question on an ask (:func:`kiln.plate_state.question_for_away`).
BED_QUESTION = "bed_question"
#: The key of the person's answer to it on their approval: the ``ref`` of the
#: question they said yes to.
BED_IS_CLEAR = "bed_is_clear"


def _printer_named(printer_name: Any) -> Any:
    """The printer a relayed call names, resolved the way the print tool
    resolves it."""
    from kiln import server as _server

    return _server._resolve_adapter(str(printer_name) if printer_name else None)


def _at_rest(adapter: Any) -> bool:
    """Whether *adapter*'s printer says, now, that no job is running on it.  A
    printer at work, one showing a fault with its job still there, or one that
    does not say, is asked nothing about its bed and has no answer about it
    taken: what is on the bed may be that job."""
    from kiln.printers.base import reading_is_at_rest

    return reading_is_at_rest(adapter.get_state())


def bed_to_ask_about(printer_name: Any) -> dict[str, Any] | None:
    """The question about the bed of *printer_name* for a person away from
    this computer (:func:`kiln.plate_state.question_for_away`), or ``None``
    when there is nothing to ask: no part on record, or a printer not at rest
    (:func:`_at_rest`).  Never raises."""
    try:
        from kiln.plate_state import question_for_away

        adapter = _printer_named(printer_name)
        asked = question_for_away(adapter)
        return asked if asked and _at_rest(adapter) else None
    except Exception:  # noqa: BLE001 -- nothing to ask; the start gate still holds the print
        logger.debug("bridge: the bed was not read", exc_info=True)
        return None


#: The refusals of a print that a part on record causes.
_BED_REFUSALS = frozenset({"PLACEMENT_PLATE_OCCUPIED", "PLATE_OCCUPIED_START_NOT_YET"})


def with_bed_question(tool: str, args: Mapping[str, Any], answer: Any) -> Any:
    """*answer*, with the question about the bed beside it
    (:data:`BED_QUESTION`, from :func:`bed_to_ask_about`) when there is one: a
    status read of one printer, and a print refused because of the part on its
    bed.  Anything else comes back as it was."""
    if not isinstance(answer, dict) or BED_QUESTION in answer:
        return answer
    if tool == "printer_status":
        about = answer.get("printer_name")
        if not about:
            return answer
    elif tool == "slice_and_print":
        error = answer.get("error") if isinstance(answer.get("error"), dict) else {}
        if error.get("code") not in _BED_REFUSALS:
            return answer
        about = args.get("printer_name")
    else:
        return answer
    asked = bed_to_ask_about(about)
    return {**answer, BED_QUESTION: asked} if asked else answer


def take_bed_answer(consent: Any, block: Mapping[str, Any], printer_name: Any) -> bool:
    """Record the person's answer that the bed is empty, when the authority
    *block* that *consent* was read from carries one (:data:`BED_IS_CLEAR`).

    Only on a person's approval of this one print, while that approval still
    stands: Kiln's servers put the answer there for a yes to a question that
    said to approve only if the bed is empty.  It is the person's answer
    whoever then starts the print.  A window or a delegation carries none.  An
    answer about a record that has changed since, or about a printer not at
    rest (:func:`_at_rest`), is not taken; the print is then refused as before.
    Never raises."""
    from kiln.print_consent import SOURCE_HOSTED_APPROVAL

    ref = block.get(BED_IS_CLEAR)
    if not isinstance(ref, str) or not ref or consent.source != SOURCE_HOSTED_APPROVAL:
        return False
    if consent.expires_at is None or time.time() >= consent.expires_at:
        return False
    try:
        from kiln import server as _server
        from kiln.plate_state import take_answer_from_away

        adapter = _printer_named(printer_name)
        taken = _at_rest(adapter) and take_answer_from_away(
            adapter, ref,
            note="the person approved this print on a question that said to approve only if the bed is empty",
        )
        if taken:
            _server._audit(
                "slice_and_print", "plate_cleared_by_persons_word",
                details={"printer": str(printer_name or ""), "through": "account_approval", "approval": str(block.get("id") or "")},
            )
        return taken
    except Exception:  # noqa: BLE001 -- not recorded: the plate still refuses the start
        logger.debug("bridge: the answer about the bed was not recorded", exc_info=True)
        return False


class NotTheApprovedBytes(RuntimeError):
    """The file that arrived is not the file the person approved."""


def _sha256_of(path: str) -> str:
    import hashlib

    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _consent_from_authority(block: Any, *, file_name: str, printer_name: Any):
    """The consent a relayed authority block stands for, or ``None``.

    Only two kinds are known — ``approval`` (a person's yes to one print)
    and ``delegation`` (an account's yes to a named agent for a while) —
    and each maps to the consent source public Kiln already grades A on
    the hosted server.  Anything else is dropped, and the call runs with
    no consent, so the gate refuses it in its own words rather than this
    module inventing a yes.  Raises :class:`NotTheApprovedBytes` when the
    approved hash and the fetched bytes disagree, which the caller turns
    into a refused call.
    """
    from kiln.print_consent import (
        SCOPE_FLEET,
        SOURCE_HOSTED_APPROVAL,
        SOURCE_HOSTED_DELEGATION,
        PrintConsent,
        as_start_event_id,
    )
    from kiln.print_signoff import new_approval_id

    if not isinstance(block, dict):
        return None
    kind = str(block.get("kind") or "")
    source = {"approval": SOURCE_HOSTED_APPROVAL, "delegation": SOURCE_HOSTED_DELEGATION}.get(kind)
    record_id = str(block.get("id") or "")
    grantor = str(block.get("grantor") or "")
    if source is None or not record_id or not grantor:
        return None
    expected = str(block.get("file_sha256") or "").strip().lower()
    if file_name and expected:
        actual = _sha256_of(file_name)
        shortest = min(len(actual), len(expected))
        if shortest < 32 or actual[:shortest] != expected[:shortest]:
            raise NotTheApprovedBytes(
                "not started: the file that arrived is not the one that was approved "
                f"({record_id}); approve the print again from the page that shows it."
            )
    # The identity is WHO SAID GO, then whose yes it rested on: the person
    # starting under their own approval is the account; an agent starting
    # under a delegation — or under the one print the person approved at
    # its asking — is "agent under account#record", never the person.
    said_go_by = str(block.get("said_go_by") or grantor)
    identity = f"{grantor}#{record_id}" if said_go_by == grantor else f"{said_go_by} under {grantor}#{record_id}"
    if kind == "approval":
        scope = None
    else:
        printers = block.get("printers")
        if printers == SCOPE_FLEET:
            scope = SCOPE_FLEET
        elif isinstance(printers, (list, tuple)) and printers:
            scope = tuple(str(p) for p in printers)
        else:
            scope = None
    until = block.get("until")
    # The printer is the one the CALL names, or none: the gate matches a
    # consent against the printer the call is aimed at, and the hosted
    # server has already held the record to the printer it was made for.
    return PrintConsent(
        tool="bridge relay",
        file_name=file_name or str(block.get("file_name") or ""),
        printer_name=str(printer_name) if printer_name else None,
        source=source,
        scope=scope,
        expires_at=float(until) if isinstance(until, (int, float)) else None,
        # Which kind of standing permission it is; a block that does not say is none in particular.
        permission=str(block.get("permission") or "") if kind == "delegation" else "",
        relayed=True,
        plate_asks=plate_yes.understood(block),
        identity=identity,
        door=str(block.get("door") or ""),
        # Printing without the bed-size check is the person's own choice on
        # their approval of this one print; an agent printing under it, or
        # under a delegation, never carries it.
        unchecked_bed=kind == "approval" and said_go_by == grantor and block.get("unchecked_bed") is True,
        # The record the servers made for this start; the print's row keeps
        # it so the ending names the start it ends.
        start_event_id=as_start_event_id(block.get("event_id")),
        # One approval starts one print; a delegation starts many.
        approval_id=new_approval_id() if kind == "approval" else "",
    )


# ---------------------------------------------------------------------------
# Default (production) dependencies
# ---------------------------------------------------------------------------


def _default_tool_caller() -> ToolCaller:
    """Invoke a registered Kiln tool by name — the same functions the MCP runs.

    Reuses the server's tool registry so every safety gate the tool already
    carries (preflight, auto-print-off default, validation) applies unchanged.

    ``ensure_runtime_config()`` is what makes that reuse real.  Importing
    ``kiln.server`` registers the tools but leaves the printer globals at
    their import-time defaults; the MCP server resolves them in ``main()``
    and the REST API in ``create_app()``, neither of which runs here.
    Without this call every printer-touching relay tool answers "No printer
    configured" on a machine whose ``~/.kiln/config.yaml`` is perfectly
    good — the browser sees "no printer" forever.
    """
    from kiln import server as _server

    _server.ensure_runtime_config()
    # The saved printers go in the registry now, not on the first relayed
    # call: the list this computer announces is read from it, and an empty
    # one tells the web "no printer set up yet" on a computer that has one.
    _server.register_configured_printers()

    def call_tool(name: str, args: dict) -> Any:
        # The same list :func:`handle_relay_request` reads, asked again here so
        # a second way into this caller cannot run a tool the list leaves out.
        if name not in BRIDGE_TOOLS:
            refused = bridge_refusal(name, args)
            # A call of the bridge's own is not refused as a relayed frame,
            # and is still not a tool: this caller runs tools only.
            raise ValueError(refused["message"] if refused else f"{name[:64]} is not a tool this computer runs.")
        tool = _server.mcp._tool_manager._tools.get(name)
        if tool is None:
            raise ValueError(f"tool {name!r} is not available on this machine")
        # A saved goal's id under the other tool's name for it, as at the
        # dispatcher this call does not pass through.
        from kiln.goal_argument import as_declared, conflict, declared_by

        declared = declared_by(tool)
        two_goals = conflict(name, declared, args)
        if two_goals is not None:
            raise ValueError(two_goals)
        args, _ = as_declared(declared, args)
        return with_bed_question(name, args, _server.run_relayed(name, lambda: tool.fn(**args)))

    return call_tool


def _saved_printers_stamp() -> tuple[int, int] | None:
    """What the saved-printers file looks like on disk right now (when it was
    last written, and its size), or ``None`` when there is no file to read.
    Two different stamps mean the saved printers may have changed."""
    try:
        from kiln.cli.config import get_config_path

        found = os.stat(get_config_path())
        return (found.st_mtime_ns, found.st_size)
    except Exception:  # noqa: BLE001 -- no file, or one that cannot be read, is "nothing saved"
        return None


def _load_saved_printers() -> None:
    """Put the printers saved on this computer in the live registry, beside
    the ones already there."""
    from kiln import server as _server

    _server.refresh_configured_printers()


def _default_artifact_fetcher(get_bearer: Callable[[], str]) -> ArtifactFetcher:
    """Fetch a saved make's geometry from the cloud to a local temp file.

    The web only holds a cloud reference; the bridge pulls the actual mesh with
    the user's credential so it has a real local path for ``slice_and_print``.

    Takes a *getter* rather than a token because a sign-in session expires
    hourly while the bridge runs for days: a string captured at construction
    would 401 on the first fetch after expiry, turning a print into an
    unexplained failure.
    """
    api = os.environ.get("KILN_API_URL", _DEFAULT_API_URL).rstrip("/")

    def fetch(token: str) -> str:
        url = f"{api}/api/artifact/{urllib.parse.quote(str(token), safe='')}"
        request = urllib.request.Request(
            url, headers=client_headers({"Authorization": f"Bearer {get_bearer()}"})
        )
        # A folder of its own, so nothing else on this computer can name the
        # copy or the notes beside it.
        from kiln.output_paths import kiln_temp_dir

        folder = tempfile.mkdtemp(prefix=_FETCH_FOLDER_PREFIX, dir=kiln_temp_dir())
        try:
            with _open_download(request, 30) as resp:
                chunk = resp.read(1 << 20)
                headers = getattr(resp, "headers", None)
                disposition = headers.get("Content-Disposition") if headers is not None else None
                # A name of Kiln's own and an ending from a fixed list: the
                # copy stays in this folder whatever the answer says.
                path = os.path.join(folder, f"model.{make_ending(chunk, disposition)}")
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as fh:
                    total = 0
                    while chunk:
                        total += len(chunk)
                        if total > _ARTIFACT_MAX_BYTES:
                            raise ValueError(
                                "The saved make is larger than Kiln downloads for a print from the web or an app. "
                                "Nothing was printed."
                            )
                        fh.write(chunk)
                        chunk = resp.read(1 << 20)
        except urllib.error.HTTPError as exc:
            shutil.rmtree(folder, ignore_errors=True)
            if 300 <= exc.code < 400:
                raise ValueError(
                    "The download of the saved make was sent somewhere else, and Kiln does not follow it. "
                    "Nothing was printed."
                ) from exc
            raise make_not_handed_over(exc.code, _refusal_body(exc)) from exc
        except BaseException:
            shutil.rmtree(folder, ignore_errors=True)
            raise
        # The notes kept with the make (the layer a relief was designed in)
        # go beside the copy, so the slice here prints in its layers.
        from kiln.served_makes import lay_notes_beside

        lay_notes_beside(token, path, bearer=get_bearer(), api=api)
        return path

    return fetch


#: The most bytes a saved make's download may be: a bound on an answer that
#: would otherwise fill this computer's memory or disk, well above any make.
_ARTIFACT_MAX_BYTES = 512 * 1024 * 1024

#: The name every download folder starts with, so only those are ever removed.
_FETCH_FOLDER_PREFIX = "kiln-relay-"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A download answered with a redirect is refused, never followed: the
    redirect would carry this computer's sign-in to whatever address it names."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ARG002, PLR0913
        return None


def _open_download(request: urllib.request.Request, timeout: float) -> Any:
    """Open a saved make's download; a redirect is refused, never followed."""
    opener = urllib.request.build_opener(_NoRedirect, urllib.request.HTTPSHandler(context=web_context()))
    return opener.open(request, timeout=timeout)


def _refusal_body(exc: urllib.error.HTTPError) -> bytes:
    """The body of a refused download, for its words; ``b""`` when unreadable."""
    try:
        return exc.read(_REFUSAL_BODY_MAX) or b""
    except Exception:  # noqa: BLE001 -- no body is no words, never a second failure
        return b""


def _discard_fetched(path: str) -> None:
    """Remove the folder a relayed call's download made, once the call is over.
    Only a download folder in Kiln's own temporary space is ever removed."""
    from kiln.output_paths import kiln_temp_dir

    folder = os.path.dirname(os.path.abspath(path))
    if not os.path.basename(folder).startswith(_FETCH_FOLDER_PREFIX):
        return
    if os.path.realpath(os.path.dirname(folder)) != os.path.realpath(kiln_temp_dir()):
        return
    shutil.rmtree(folder, ignore_errors=True)


def observe_addresses(
    api: str, bearer: str, nonce: str, *, post: Callable[[int], bool] | None = None,
) -> dict[str, bool]:
    """``POST /api/bridge/observe`` once per address family, each carrying
    *nonce*.  Returns ``{"v4": bool, "v6": bool}`` — which sides answered.
    *post* is the per-family request (injected by tests); the default binds
    a plain HTTPS connection to one family so the relay sees THAT side."""
    import socket

    do_post = post or (lambda family: _post_observe(api, bearer, nonce, family))
    shown: dict[str, bool] = {}
    for label, family in (("v4", socket.AF_INET), ("v6", socket.AF_INET6)):
        try:
            shown[label] = bool(do_post(family))
        except Exception:  # noqa: BLE001 — a family this machine lacks is not an error
            logger.debug("bridge: no %s route to the relay", label, exc_info=True)
            shown[label] = False
    return shown


def _post_observe(api: str, bearer: str, nonce: str, family: int) -> bool:
    """One observe request over one address family.  True on a 2xx."""
    import http.client
    import socket
    from urllib.parse import urlsplit

    parts = urlsplit(api)
    host = parts.hostname or ""
    secure = parts.scheme == "https"
    port = parts.port or (443 if secure else 80)
    infos = socket.getaddrinfo(host, port, family, socket.SOCK_STREAM)
    if not infos:
        return False
    sockaddr = infos[0][4]

    class _Bound(http.client.HTTPSConnection if secure else http.client.HTTPConnection):
        # http.client picks whichever family resolves first; this one is
        # told which side of the machine to speak from.
        def connect(self) -> None:
            raw = socket.socket(family, socket.SOCK_STREAM)
            raw.settimeout(self.timeout)
            raw.connect(sockaddr)
            if secure:
                raw = web_context().wrap_socket(raw, server_hostname=host)
            self.sock = raw

    conn = _Bound(host, port, timeout=10)
    try:
        conn.request(
            "POST", "/api/bridge/observe", body=json.dumps({"nonce": nonce}),
            headers={"Authorization": f"Bearer {bearer}", "Content-Type": "application/json"},
        )
        return 200 <= conn.getresponse().status < 300
    finally:
        conn.close()


def _read_license(*, verify: bool = False) -> str:
    """The bearer this machine presents to the relay, or ``""`` if there is none.

    ``verify`` is the session resolver's: one exchange with the server on a
    session the clock still vouches for, for a caller the server has just
    refused (``kiln bridge status`` on a bridge that is running but cannot
    connect).

    Routes through :func:`kiln.auth_session.resolve_api_bearer` — the one
    resolver every authenticated Kiln API caller uses — so the ``kiln
    signin`` / ``kiln pair`` session is used and transparently refreshed
    near expiry.

    It has to be that resolver and not a local re-read.  A check of only
    the env var and ``license_key`` in ``~/.kiln/config.yaml`` — neither of
    which sign-in writes — would tell a fully signed-in machine "Bridge:
    signed out.  Sign in first: kiln signin", by the one command that could
    not fix it.  The relay accepts a Supabase JWT, so the session is a valid
    bearer.  License keys are retired
    (:data:`kiln.auth_session.LICENSE_KEYS_RETIRED`), so neither the env var
    nor the ``config.yaml`` entry is read: the relay refuses a key.
    """
    try:
        from kiln.auth_session import resolve_api_bearer

        return resolve_api_bearer(verify=verify).token.strip()
    except Exception:  # never let auth resolution break the bridge
        logger.debug("session bearer resolution failed", exc_info=True)
        return ""


def _running_version() -> str:
    """The Kiln version THIS process is actually running, read from the
    imported module (frozen at import), not the installed distribution's
    metadata.

    One helper for both readers (the relay handshake and the state file) so the
    version the server sees and the version ``kiln bridge status`` reports can
    never drift into disagreeing about one process.
    """
    try:
        from kiln import __version__ as _v  # noqa: PLC0415

        return str(_v)
    except Exception:  # noqa: BLE001 -- version introspection is never fatal
        return ""


def _device_fingerprint() -> str:
    """Stable per-machine id the activation-cap accounting expects (env or MAC)."""
    fp = os.environ.get("KILN_DEVICE_FINGERPRINT", "").strip()
    if fp:
        return fp
    import uuid

    return f"bridge-{uuid.getnode():x}"


#: Longest device name the handshake will carry.  A hostname is for telling
#: one of a person's computers from another on a web page, and nothing past
#: this length helps with that.
_DEVICE_NAME_MAX = 64


def _device_name() -> str:
    """This computer's name, as a person would recognize it, or ``""``.

    Rides the handshake so the web page can say which computer is offline.
    Kept to printable ASCII (it travels as an HTTP header), with a trailing
    ``.local`` dropped.  Never raises: an unnamed computer is still a
    computer.
    """
    try:
        import socket

        raw = str(socket.gethostname() or "").strip()
    except Exception:  # noqa: BLE001 -- a name is a courtesy, never a requirement
        return ""
    if raw.lower().endswith(".local"):
        raw = raw[: -len(".local")]
    clean = "".join(ch for ch in raw if 32 <= ord(ch) < 127).strip()
    return clean[:_DEVICE_NAME_MAX]


def _device_platform() -> str:
    """``windows``, ``macos`` or ``linux`` for this computer, else ``""``.

    The web page uses it to say the right words for the computer that is
    OFFLINE, which may not be the one the browser is on.  Only the three
    platforms the page has words for are named.
    """
    import sys

    word = str(sys.platform or "").lower()
    if word.startswith("win"):
        return "windows"
    if word == "darwin":
        return "macos"
    if word.startswith("linux"):
        return "linux"
    return ""


# ---------------------------------------------------------------------------
# Network loop
# ---------------------------------------------------------------------------


def _alias_beside_a_saved_name(registry: Any, name: str) -> bool:
    """True when *name* is the active-printer alias
    (:data:`kiln.registry.ACTIVE_ALIAS`) AND the same machine is also
    registered under a name its owner saved.  Asked of the registry
    (``aliases_of``), so two different printers are never merged by name."""
    from kiln.registry import ACTIVE_ALIAS

    if name.strip().lower() != ACTIVE_ALIAS:
        return False
    try:
        others = [n for n in registry.aliases_of(name) if str(n).strip().lower() != ACTIVE_ALIAS]
    except Exception:  # noqa: BLE001 -- unsure: keep the name, routing still works
        return False
    return bool(others)


def _shows_codes() -> bool:
    """Whether a print's code can be put on this computer's screen."""
    try:
        from kiln import screen_code

        return bool(screen_code.screen_available())
    except Exception:  # noqa: BLE001 -- unsure: say nothing, and no code is handed over
        return False


class BridgeClient:
    """Holds the outbound relay websocket and dispatches inbound calls.

    Concurrency: each inbound request runs in a worker thread
    (``asyncio.to_thread``) so a slow ``slice_and_print`` never blocks status /
    monitor polls on the same socket, and its reply is sent whenever it's ready.
    Reconnects with exponential backoff so a dropped link self-heals.
    """

    def __init__(
        self,
        *,
        license_key: str | None = None,
        relay_url: str | None = None,
        call_tool: ToolCaller | None = None,
        fetch_artifact: ArtifactFetcher | None = None,
    ) -> None:
        #: An explicitly supplied bearer pins the credential (tests);
        #: otherwise it is resolved fresh on every use — see :meth:`_bearer`.
        self._pinned_license = license_key
        self._url = relay_url or os.environ.get("KILN_RELAY_URL", _DEFAULT_RELAY_URL)
        #: The tool caller is built lazily (see :meth:`_ensure_tool_caller`):
        #: the bridge dials first and builds the tools in the background; a
        #: request that arrives before they are ready waits for them.
        self._call_tool: ToolCaller | None = call_tool
        self._tools_lock = threading.Lock()
        self._tools_error: Exception | None = None
        self._stranded_watch: threading.Event | None = None
        self._fetch_artifact = fetch_artifact or _default_artifact_fetcher(self._bearer)
        self._stop = False
        #: The open socket and its loop, so :meth:`stop` can close the socket
        #: cleanly from a signal handler instead of leaving the kernel to FIN
        #: it whenever the process dies.
        self._ws: Any = None
        self._loop: asyncio.AbstractEventLoop | None = None
        #: The printer list last sent down the socket (``None``: nothing sent
        #: on this connection yet), so a registry that has not changed is not
        #: announced again after every call.
        self._announced: tuple[str, ...] | None = None
        #: The fault frame last sent on THIS connection (``None``: none), so
        #: a cleared fault is announced only where a fault was announced.
        self._fault_sent: dict[str, str] | None = None
        #: True once this client has loaded this computer's own printers
        #: (the default tool caller's build); a caller handed in from
        #: outside brings its own printers and is never refreshed.
        self._reads_saved_printers = False
        #: The saved-printers file as it looked when the registry was last
        #: filled from it, so the file is read again only when it changes.
        self._saved_stamp: tuple[int, int] | None = None
        self._saved_lock = threading.Lock()

    def _ensure_tool_caller(self) -> ToolCaller | None:
        """The tool caller, built on first use and shared by every caller after.

        One build per client, under a lock, so the warm-up thread and a
        request that arrives mid-warm-up never import ``kiln.server`` twice
        or race on ``ensure_runtime_config()``.  A build that fails is
        remembered (``_tools_error``) and never retried: the failure is a
        broken install, not a blip, and retrying it per request would turn
        every relayed call into a ten-second import attempt.  Returns ``None``
        after such a failure; the caller decides what to say.
        """
        with self._tools_lock:
            if self._call_tool is None and self._tools_error is None:
                try:
                    # Stamped before the build reads the file, so a printer
                    # saved while the tools load is picked up by the next look.
                    stamp = _saved_printers_stamp()
                    self._call_tool = _default_tool_caller()
                    self._saved_stamp = stamp
                    self._reads_saved_printers = True
                except Exception as exc:  # noqa: BLE001 -- a broken install must not kill the socket
                    self._tools_error = exc
                    logger.warning(
                        "bridge: the printer tools could not be loaded (%s: %s); "
                        "relayed calls will be refused until `%s` is run here.",
                        type(exc).__name__, exc, kiln_command("doctor"),
                    )
            return self._call_tool

    def _tools_refusal(self) -> dict[str, str]:
        """The state-file words for a bridge whose tools failed to load, or
        ``{}``: splatted into :func:`write_bridge_state` so ``kiln bridge
        status`` names the fault instead of reading "on, connected"."""
        exc = self._tools_error
        if exc is None:
            return {}
        return {
            "refusal": REFUSAL_TOOLS_UNAVAILABLE,
            "refusal_detail": f"{type(exc).__name__}: {exc}",
        }

    def _fault(self) -> dict[str, str] | None:
        """The fault this computer tells the relay about, or ``None``.

        Same words as the state file's refusal, in the wire shape the relay
        stores on the live connection and the web shows beside the device:
        a connected row that says "needs attention" instead of letting the
        reader believe a print will reach the printer.
        """
        exc = self._tools_error
        if exc is None:
            return None
        return {
            "reason": REFUSAL_TOOLS_UNAVAILABLE,
            "detail": f"{type(exc).__name__}: {exc}",
        }

    async def _send_fault(self, ws, fault: dict[str, str] | None) -> None:
        """Tell the relay this computer's fault (or, with ``None``, that the
        one it was told is gone).  Best-effort, like the announce."""
        with contextlib.suppress(Exception):
            await ws.send(json.dumps({"fault": fault}))
            self._fault_sent = fault

    def _publish_warm_up_result(self) -> None:
        """From the warm-up thread: hand the outcome to the loop.

        Both effects -- the state-file stamp and the fault frame -- run ON
        the loop, which owns the socket and checks the live socket before
        writing.  A fault is sent when there is one; a clearing ``null`` only
        where a fault was sent on this connection.
        """
        loop = self._loop
        if loop is None:
            return
        refusal = self._tools_refusal()
        fault = self._fault()

        def _on_loop() -> None:
            ws = self._ws
            if ws is None:
                return  # the link dropped meanwhile; "connected" is the loop's call
            if refusal:
                write_bridge_state(connected=True, **refusal)
            if fault is not None or self._fault_sent is not None:
                asyncio.ensure_future(self._send_fault(ws, fault))

        with contextlib.suppress(RuntimeError):  # the loop is already gone
            loop.call_soon_threadsafe(_on_loop)

    def _warm_up(self) -> None:
        """Body of the ``kiln-bridge-tools-warmup`` thread: load the tools,
        tell the loop how that went, then start the stranded cool-down watch
        that needs them.  It runs beside the dial.  With the tools missing
        the watch is not attempted and gets a placeholder event instead."""
        self._ensure_tool_caller()
        self._publish_warm_up_result()
        if self._tools_error is None:
            self._stranded_watch = _start_stranded_cooldown_watch()
        else:
            self._stranded_watch = threading.Event()

    def _start_warm_up(self) -> None:
        """Start the warm-up thread, once per process (daemon: never holds
        shutdown).  A reconnect calls this again and finds it already done."""
        global _warmup_started
        with _warmup_lock:
            if _warmup_started:
                return
            _warmup_started = True
        threading.Thread(
            target=self._warm_up, name="kiln-bridge-tools-warmup", daemon=True,
        ).start()

    def _bearer(self) -> str:
        """The credential to present, resolved at the moment it is used.

        Deliberately not cached.  A ``kiln signin`` session token expires in
        about an hour and the bridge is a daemon that runs for days, so a
        bearer captured at construction would be dead by the first reconnect
        and the client would retry forever with a credential the relay can
        only refuse.  Re-resolving lets
        :func:`kiln.auth_session.resolve_api_bearer` hand back a refreshed
        token, which is the whole reason that resolver exists.  A bearer
        passed in explicitly is honored as-is and never re-read.
        """
        return self._pinned_license or _read_license()

    def _auth_headers(self, bearer: str | None = None) -> dict[str, str]:
        """The relay handshake's headers.

        *bearer* is the credential :meth:`run` resolved for this attempt --
        passed in so one attempt resolves it once, not once for the
        signed-in check and again here (each resolve can be a refresh
        exchange).  Left out, it is resolved here, which is what a caller
        outside the loop wants.

        With no live credential the handshake still carries the lapsed
        session's token (:func:`kiln.auth_session.lapsed_session_token`), so
        the relay can record whose sign-in lapsed and say so at every door
        instead of "offline".  The relay refuses it either way.
        """
        if bearer is None:
            bearer = self._bearer()
        if not bearer and not self._pinned_license:
            try:
                from kiln.auth_session import lapsed_session_token

                bearer = lapsed_session_token()
            except Exception:  # never let auth resolution break the bridge
                logger.debug("lapsed session token unreadable", exc_info=True)
        headers = client_headers({
            "Authorization": f"Bearer {bearer}",
            "X-Kiln-Device-Fingerprint": _device_fingerprint(),
        })
        # The version this process runs, the one the state file reports.
        headers[CLIENT_VERSION_HEADER] = _running_version()
        # Who this computer is, in words a person recognizes: the relay files
        # one presence row per fingerprint, and the web page shows each row
        # by this name with its own connected/offline state, so the reader
        # can tell which of their computers dropped.  Sent only when known,
        # so an unnamed machine reads as unnamed rather than as "".
        name = _device_name()
        if name:
            headers["X-Kiln-Device-Name"] = name
        platform = _device_platform()
        if platform:
            headers["X-Kiln-Device-Platform"] = platform
        # The same install id an approval ask names (:data:`_MACHINE_HEADER`),
        # so a window a person opens on this machine covers the prints the
        # relay brings to it.
        machine = _machine_id()
        if machine:
            headers[_MACHINE_HEADER] = machine
        # The printers set up on this computer, so a call from the web that
        # names one is routed here and not to another computer on the same
        # account.  Only when the list is known AND non-empty: before the
        # tools have loaded the registry is empty for the wrong reason, and
        # an empty header would tell the relay "no printers" about a
        # computer that has them.  The announce frame that follows the
        # connect carries the real list either way.
        printers = self._printers()
        if printers:
            headers["X-Kiln-Printers"] = ",".join(printers)
        return headers

    def _printers(self) -> tuple[str, ...] | None:
        """The printer names this computer's registry holds, one per printer,
        or ``None`` while they cannot be known yet.

        The registry holds the active printer twice: under the name its owner
        saved and under ``default``, the alias for whichever printer is
        active.  The alias is left out whenever the same machine has a saved
        name beside it, so each printer is announced once; alone, it is the
        printer's only name and is announced.  Every saved name is kept, so
        a call naming any of them still routes here; a call naming
        ``default`` routes as the active printer.

        The registry is filled by ``ensure_runtime_config()`` inside the
        tool caller's build; until then an empty registry means "not
        loaded", not "none".  Never raises: an unreadable registry is an
        unknown one.
        """
        if getattr(self, "_call_tool", None) is None:
            return None
        try:
            from kiln.registry import get_printer_registry

            registry = get_printer_registry()
            names = [str(n) for n in registry.list_names()]
            return tuple(n for n in names if not _alias_beside_a_saved_name(registry, n))
        except Exception:  # noqa: BLE001 -- the list is routing help, never a requirement
            logger.debug("bridge: printer registry unreadable", exc_info=True)
            return None

    def _sync_saved_printers(self) -> None:
        """Bring the registry up to date with the printers saved on this
        computer, when the saved file has changed since it was last read.

        A printer saved by another program while this bridge is running (a
        setup command, the person's own agent) joins the list this computer
        announces, with no restart.  Costs one look at the file's stamp when
        nothing changed.  Does nothing until the tools have loaded, so the
        list is never read while it is empty for the wrong reason; nothing
        is ever removed, so a file caught half-written cannot shrink the
        list.  Runs on a worker thread and never raises.
        """
        if not getattr(self, "_reads_saved_printers", False):
            return
        stamp = _saved_printers_stamp()
        with self._saved_lock:
            if stamp == self._saved_stamp:
                return
            try:
                _load_saved_printers()
            except Exception:  # noqa: BLE001 -- the next look tries again
                logger.debug("bridge: saved printers could not be read", exc_info=True)
                return
            self._saved_stamp = stamp

    async def _watch_saved_printers(self, ws) -> None:
        """While this connection lives, notice a change to the printers saved
        on this computer and announce it, without waiting for a relayed call.
        The look runs on a worker thread, never on the receive loop."""
        while getattr(self, "_ws", None) is ws:
            await asyncio.sleep(SAVED_PRINTERS_CHECK_S)
            with contextlib.suppress(Exception):
                await asyncio.to_thread(self._sync_saved_printers)
                await self._announce_if_changed(ws)

    async def _ask_for_marks(self, ws) -> None:
        """While this connection lives, ask the person's account for the marks
        made on these printers elsewhere, on the website or at another
        computer, so that one holds here with nobody at this computer: once
        the printers are announced, again when the list changes, and every so
        often (:func:`kiln.machine_repair_courier.ask`).  On a worker thread,
        never on the receive loop."""
        from kiln import machine_repair_courier

        while getattr(self, "_ws", None) is ws:
            if not getattr(self, "_announced", None):
                await asyncio.sleep(1.0)
                continue
            asked_for = self._announced
            again = time.monotonic() + await asyncio.to_thread(machine_repair_courier.ask)
            while time.monotonic() < again and self._announced == asked_for and self._ws is ws:
                await asyncio.sleep(1.0)

    async def _announce(self, ws, printers: tuple[str, ...]) -> None:
        """Tell the relay which printers are here, and that this computer
        has a screen a print's code can be shown on, when it has one, and
        that it can ask about a sliced plate (:mod:`kiln.plate_yes`).
        Best-effort: a frame that cannot be sent leaves the relay routing
        this computer as it was."""
        with contextlib.suppress(Exception):
            said: dict[str, Any] = {"printers": list(printers), "asks_with_plate": True}
            if _shows_codes():
                said["shows_codes"] = True
            await ws.send(json.dumps({"announce": said}))
            self._announced = printers

    async def _announce_when_ready(self, ws) -> None:
        """Send the first announce of this connection once the printers are
        known: at once on a reconnect, or when the warm-up finishes on the
        first dial.  Waits on a worker thread, never on the receive loop."""
        if self._printers() is None:
            with contextlib.suppress(Exception):
                await asyncio.to_thread(self._ensure_tool_caller)
        printers = self._printers()
        if printers is not None and getattr(self, "_ws", None) is ws:
            await self._announce(ws, printers)

    async def _announce_if_changed(self, ws) -> None:
        """The registry-change hook: after a relayed call (which may have
        added or removed a printer) and after each look at the saved
        printers, announce again only if the list moved.
        Nothing is sent before this connection's first announce has gone
        out -- that one waits for the tools, and must not be pre-empted by a
        list read while they are still loading."""
        printers = self._printers()
        announced = getattr(self, "_announced", None)
        if announced is not None and printers is not None and printers != announced:
            await self._announce(ws, printers)

    def _dispatch_frame(self, ws, req: Any) -> asyncio.Task | None:
        """Route one inbound frame: the relay's observe request is answered
        off to the side; everything else is a tool call.  Each runs as its
        own task so a slow address family or a slow slice never holds the
        socket's receive loop."""
        if not isinstance(req, dict):
            return None
        if "observe_nonce" in req:
            return asyncio.create_task(self._show_addresses(str(req["observe_nonce"])))
        return asyncio.create_task(self._handle_and_reply(ws, req))

    async def _show_addresses(self, nonce: str) -> None:
        """Show the relay this machine from each address family it has.

        Why: the relay tells "printing from the web at home" from "from
        miles away" by whether the browser arrives from the same public
        address as this machine — and a home usually has an IPv4 and an
        IPv6 side, while the socket shows only the one it happened to
        dial out over.  So the relay hands the bridge a nonce, and the
        bridge makes one small request per family carrying it; the relay
        records where each request CAME FROM.  Nothing is claimed in the
        body — an address a client could name is an address a client
        could forge — and a family this machine cannot reach is simply not
        shown.  Best-effort throughout; the print path never waits on it.
        """
        api = os.environ.get("KILN_API_URL", _DEFAULT_API_URL).rstrip("/")
        try:
            await asyncio.to_thread(observe_addresses, api, self._bearer(), nonce)
        except Exception:  # noqa: BLE001 — a missed observation is a coarser answer, never a fault
            logger.debug("bridge: address observation failed", exc_info=True)

    def _relay(self, req: dict) -> dict:
        """One relayed call, start to envelope, on a worker thread.

        Waits for the tool caller here -- a request that lands during the
        warm-up blocks on the import, but on this thread, never on the
        socket's receive loop.  If the tools never loaded, the call runs
        against a caller that refuses it in words naming the fix, so the
        browser gets the ordinary error envelope rather than a timeout.  (The
        state file already says why: the loop stamps the refusal on every
        connect, and the warm-up hands it the first one.)
        """
        call_tool = self._ensure_tool_caller()
        if call_tool is None:
            unavailable = ToolsUnavailable(self._tools_error)

            def call_tool(name: str, args: dict) -> Any:  # noqa: ARG001
                raise unavailable

        # A printer saved since this bridge started is known before the call
        # runs, so a call naming it is answered about that printer.
        self._sync_saved_printers()

        # The download a call makes is removed when the call is over: the
        # print has its own copy by then, and nothing piles up on this disk.
        fetched: list[str] = []

        def fetch(token: str) -> str:
            path = self._fetch_artifact(token)
            fetched.append(path)
            return path

        try:
            return handle_relay_request(req, call_tool=call_tool, fetch_artifact=fetch)
        finally:
            for path in fetched:
                _discard_fetched(path)

    async def _handle_and_reply(self, ws, req: dict) -> None:
        resp = await asyncio.to_thread(self._relay, req)
        with contextlib.suppress(Exception):
            # socket gone; the server times that call out
            await ws.send(json.dumps(resp))
        await self._announce_if_changed(ws)

    def _session_verdict(self, *, verify: bool) -> Any:
        """The session resolver's answer, or ``None`` when it cannot be asked.

        A pinned bearer is never a session, so it is never asked about.
        ``verify`` is the resolver's own: one exchange with the server on a
        token the clock still vouches for.
        """
        if self._pinned_license is not None:
            return None
        try:
            from kiln.auth_session import resolve_session_bearer

            if verify:
                return resolve_session_bearer(verify=True)
            return resolve_session_bearer()
        except Exception:  # diagnosis must never break the loop
            logger.debug("session-state check failed", exc_info=True)
            return None

    async def run(self) -> None:
        # Resolved once here and once per later attempt (see the loop): a
        # resolve can be a refresh exchange, and the old shape did two per
        # attempt -- this check and again inside ``_auth_headers``.
        bearer: str | None = self._bearer()
        if not bearer:
            raise RuntimeError(
                "Not signed in, so the relay can't route to this machine. "
                f"Run `{kiln_command('signin')}` (or `{kiln_command('pair')}`), then enable web control."
            )
        import websockets  # local import: only needed when actually running

        self._loop = asyncio.get_running_loop()
        self._install_stop_signal()
        backoff = 1.0
        refusals = 0  # consecutive handshake refusals in this outage
        # One server-side session check per outage -- once it has ANSWERED.
        # A probe the server did not answer (``degraded``) is asked again
        # after the signed-out interval of sleeps, or a dead session behind
        # a proxy blip retries every minute for ever with no "run kiln
        # signin".
        probed = False
        probe_verdict = False
        slept_since_probe = 0.0
        said_signin = False  # the hint, once per signed-out stretch
        said_certificate = False  # the same, for a certificate this computer does not accept
        write_bridge_state(connected=False)  # advertise "running"; flips true on connect
        while not self._stop:
            try:
                if bearer is None:
                    bearer = self._bearer()  # fresh for this attempt; a token ages
                async with websockets.connect(
                    self._url, additional_headers=self._auth_headers(bearer), **socket_tls(self._url)
                ) as ws:
                    bearer = None  # spent: the next attempt resolves its own
                    self._ws = ws
                    self._announced = None
                    self._fault_sent = None
                    logger.info("bridge connected to relay")
                    write_bridge_state(connected=True, **self._tools_refusal())
                    # Connected is on disk; NOW load the tools, beside the
                    # socket, so a reconnect shows as connected without
                    # waiting on the tools.
                    self._start_warm_up()
                    # A fault found on an earlier connection is told again on
                    # this one: the relay keeps it per live connection.
                    fault = self._fault()
                    if fault is not None:
                        asyncio.create_task(self._send_fault(ws, fault))
                    # Which printers are here, the moment that is known, so
                    # the relay routes a call for one of them to this
                    # computer and not to another on the same account.
                    announce = asyncio.create_task(self._announce_when_ready(ws))
                    # And any printer saved later, for as long as this
                    # connection lives.
                    watch = asyncio.create_task(self._watch_saved_printers(ws))
                    asks = asyncio.create_task(self._ask_for_marks(ws))
                    backoff = 1.0
                    refusals = 0
                    probed = False
                    probe_verdict = False
                    slept_since_probe = 0.0
                    said_signin = False
                    said_certificate = False
                    try:
                        async for raw in ws:
                            try:
                                req = json.loads(raw)
                            except Exception:
                                continue  # ignore a malformed frame, keep the link
                            self._dispatch_frame(ws, req)
                    finally:
                        self._ws = None
                        announce.cancel()
                        watch.cancel()
                        asks.cancel()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                bearer = None  # never retry with the credential that just failed
                certificate = certificate_refusal(exc)
                write_bridge_state(
                    connected=False,
                    refusal=REFUSAL_CERTIFICATE if certificate else None,
                    refusal_detail=certificate,
                )
                if certificate and not said_certificate:
                    said_certificate = True
                    logger.warning("bridge: %s", " ".join(certificate_words(self._url, certificate)))
                # A handshake refusal (403) is the relay refusing our
                # credential.  A sustained refusal asks the server once per
                # outage whether the session renews; one it will not renew
                # is said once ("run kiln signin") and retried in minutes.
                # A session it renews reconnects with the new token on the
                # ordinary backoff.
                signed_out = False
                if "403" in str(exc):
                    refusals += 1
                    session = self._session_verdict(verify=False)
                    state = getattr(session, "state", None)
                    may_ask = not probed or (
                        not probe_verdict and slept_since_probe >= SIGNED_OUT_RETRY_S
                    )
                    if (
                        state not in ("needs_signin", "signed_out")
                        and refusals >= SUSTAINED_REFUSALS
                        and may_ask
                    ):
                        probed = True
                        slept_since_probe = 0.0
                        session = self._session_verdict(verify=True)
                        state = getattr(session, "state", None)
                        probe_verdict = state in PROBE_VERDICTS
                        if not probe_verdict:
                            logger.info(
                                "bridge: the server could not be asked about the session "
                                "(%s); asking again in %.0f minutes.",
                                state or "no answer",
                                SIGNED_OUT_RETRY_S / 60,
                            )
                        if state == "refreshed":
                            logger.info(
                                "bridge: the relay kept refusing a token the clock "
                                "called valid; the server renewed the session, so "
                                "the refusal was not the session. Reconnecting with "
                                "the new token."
                            )
                    if state in ("needs_signin", "signed_out"):
                        signed_out = True
                        suspended = _session_is_suspended()
                        # Said on disk too, so ``kiln bridge status`` can
                        # name the reason without reaching the server.
                        write_bridge_state(
                            connected=False,
                            refusal=REFUSAL_ACCOUNT_SUSPENDED if suspended else REFUSAL_SESSION_EXPIRED,
                            refusal_detail=str(getattr(session, "detail", "") or ""),
                        )
                        if not said_signin:
                            said_signin = True
                            if suspended:
                                # No sign-in advice: it would not help, and
                                # the sentence already says where to write.
                                logger.warning(
                                    "bridge: %s The bridge will check again every "
                                    "%.0f minutes.",
                                    getattr(session, "detail", None)
                                    or "the Kiln account behind this bridge is suspended.",
                                    SIGNED_OUT_RETRY_S / 60,
                                )
                            else:
                                logger.warning(
                                    "bridge: %s Run `%s` on this machine, "
                                    "and the bridge will reconnect on its own "
                                    "(checking again every %.0f minutes until then).",
                                    getattr(session, "detail", None)
                                    or "your Kiln session has expired and can't "
                                    "refresh itself.",
                                    kiln_command("signin"),
                                    SIGNED_OUT_RETRY_S / 60,
                                )
                if signed_out:
                    backoff = SIGNED_OUT_RETRY_S
                logger.info("bridge link down (%s); retrying in %.0fs", exc, backoff)
                await asyncio.sleep(backoff)
                slept_since_probe += backoff
                backoff = SIGNED_OUT_RETRY_S if signed_out else min(backoff * 2, 60.0)

    def stop(self) -> None:
        """Leave the loop, and close the socket properly on the way out.

        A clean close (code 1000) reaches the relay as a websocket close
        frame, so it unregisters this computer and stamps its row the same
        instant; a process that simply dies leaves that to the kernel's FIN,
        which the relay also sees -- but only once the socket actually
        tears down.  Safe from any thread: the close is handed to the loop.
        """
        self._stop = True
        ws, loop = getattr(self, "_ws", None), getattr(self, "_loop", None)
        if ws is None or loop is None or loop.is_closed():
            return

        def _close() -> None:
            with contextlib.suppress(Exception):
                asyncio.ensure_future(ws.close(1000))

        with contextlib.suppress(RuntimeError):  # the loop is already gone
            loop.call_soon_threadsafe(_close)

    def _install_stop_signal(self) -> None:
        """On POSIX, make SIGTERM -- what ``kiln bridge disable`` and
        launchd/systemd send -- a clean :meth:`stop` instead of an abrupt
        exit, so the relay is told goodbye rather than finding out.  Windows
        has no handler to run under TerminateProcess; there the kernel's FIN
        does the telling, and the relay reacts to it within milliseconds."""
        if os.name == "nt" or self._loop is None:
            return
        import signal

        with contextlib.suppress(AttributeError, NotImplementedError, RuntimeError, ValueError):
            self._loop.add_signal_handler(signal.SIGTERM, self.stop)


def _state_path() -> str:
    return os.path.expanduser(_STATE_FILE)


def read_bridge_state() -> dict[str, Any]:
    """Return the running bridge's last-written liveness state, or ``{}``.

    Consumed by ``kiln bridge status``; never raises on a missing or corrupt
    file (a bridge that isn't running simply has no state).
    """
    try:
        with open(_state_path(), encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


#: Written to the state file when the relay is refusing this bridge over
#: its sign-in — the one disconnect a restart cannot fix.  Same vocabulary
#: the relay records on the account's registration, so every reader on
#: either side says the same thing.
REFUSAL_SESSION_EXPIRED = "session_expired"
#: Written when the relay refuses this bridge because the account behind it
#: is suspended over a Terms of Use matter.  Signing in again does not help,
#: so the loop never advises it; the resolver's sentence names the next step.
REFUSAL_ACCOUNT_SUSPENDED = "account_suspended"

#: Written when the bridge IS connected but its own printer tools failed to
#: load (``kiln.server`` would not import), so every relayed call is refused
#: locally.  The one refusal that coexists with ``connected``: the relay is
#: not turning this bridge away, this computer is.  ``kiln bridge status``
#: reads it to say so rather than "on, connected".
REFUSAL_TOOLS_UNAVAILABLE = "tools_unavailable"
_REFUSALS_WHILE_CONNECTED = frozenset({REFUSAL_TOOLS_UNAVAILABLE})

#: Written when THIS computer does not accept the security certificate of
#: Kiln's servers, so the bridge never reaches them.  Signing in again does
#: not help; ``kiln bridge status`` says what does.
REFUSAL_CERTIFICATE = "server_certificate"


def _web_connection_trouble(exc: Exception, host: str) -> str:
    """Why an unsigned knock at *host* failed and what to do, or ``""`` when
    the failure is the server's own "not signed in"."""
    from websockets import exceptions as ws

    let_through = f"add {host} to the addresses this computer reaches without the proxy, or ask whoever runs the network."
    if isinstance(exc, ws.InvalidStatus):
        status = exc.response.status_code
        if status in (401, 403):
            return ""
        if status == 429 or status >= 500:
            return (
                "Kiln's servers answered but aren't taking connections right now. The bridge keeps trying; "
                "wait a few minutes, then run this again."
            )
        return (
            "Something other than Kiln's servers answered, such as a network's sign-in page. "
            "Open a web page to see if this network wants you to sign in, then run this again."
        )
    # Named by text: older websockets releases have neither proxy error.
    proxy_errors = tuple(getattr(ws, name) for name in ("ProxyError", "InvalidProxy") if hasattr(ws, name))
    if isinstance(exc, ImportError) and "socks" in str(exc).lower():
        return f"This computer goes through a SOCKS proxy, which the bridge can't use: {let_through}"
    if isinstance(exc, proxy_errors):
        return f"The proxy this computer goes through didn't let the bridge connect: {let_through}"
    return "Kiln's servers didn't answer. Check that this computer is online, then run this again."


def web_connection_check(timeout: float = 8.0) -> dict[str, Any] | None:
    """``kiln doctor``'s line on the bridge's own way to Kiln's servers, or
    ``None`` on a computer that is not signed in, where no bridge runs.

    Opens the same connection the bridge opens, with no sign-in on it.  Kiln's
    servers turn that away as not signed in, and only that answer (or an open
    connection) proves the way is clear: a proxy's refusal, or a server that is
    not taking connections, is a warning with its own reason.
    """
    from kiln.auth_session import _read_tokens

    if not _read_tokens().get("access_token"):
        return None
    url = os.environ.get("KILN_RELAY_URL", _DEFAULT_RELAY_URL)

    async def knock() -> None:
        import websockets

        async with websockets.connect(
            url, additional_headers=client_headers(), open_timeout=timeout, **socket_tls(url)
        ):
            pass

    line: dict[str, Any] = {"name": "web_connection", "ok": True}
    try:
        asyncio.run(knock())
    except Exception as exc:  # noqa: BLE001 -- every failure is an answer here
        certificate = certificate_refusal(exc)
        if certificate:
            return {**line, "ok": False, "detail": " ".join(certificate_words(url, certificate))}
        trouble = _web_connection_trouble(exc, urllib.parse.urlsplit(url).hostname or "Kiln's servers")
        if trouble:
            logger.debug("web connection check: %s", exc)
            return {
                **line,
                "warn": True,
                "detail": f"Prints from the web or an app can't reach this computer just now. {trouble}",
            }
    return {**line, "detail": "Kiln's servers answer on the connection the bridge uses"}


# The tools warm-up runs once per process, however many times the socket
# reconnects; these guard that.
_warmup_lock = threading.Lock()
_warmup_started = False


def _session_is_suspended() -> bool:
    """Whether the persisted sign-in verdict says the account is suspended.
    Read off the token file alone, never the network; ``False`` on any doubt."""
    try:
        from kiln.auth_session import rejected_reason

        return rejected_reason() == REFUSAL_ACCOUNT_SUSPENDED
    except Exception:  # noqa: BLE001 - a wording choice, never a crash
        return False


def write_bridge_state(
    *, connected: bool, refusal: str | None = None, refusal_detail: str = "",
) -> None:
    """Advertise THIS process as the running bridge (best-effort, never raises).

    ``since`` is preserved across a reconnect flap so status can honestly say
    "connected for 2h" rather than resetting on every dropped frame.

    ``refusal`` names why the relay is turning this bridge away when the
    loop has established that (today: the session behind it lapsed), with
    ``refusal_detail`` as the resolver's own sentence; both are cleared by
    the next connect.  A local reader (``kiln bridge status``) can then say
    "signed out" even when it cannot reach the server to ask.

    ``version`` is the version this process is RUNNING, and it is the only
    place that fact is recorded on the machine.  A daemon started by launchd
    six weeks ago holds the code it imported then; every command typed since
    reports what is on disk now.  Writing it here is what lets
    ``kiln bridge status`` notice the two have parted company (see
    :mod:`kiln.bridge_version`).  Written on connect and on drop — never per
    relayed call, so nothing about a print touches this file.
    """
    from kiln.serve_siblings import TAKES_SAVED_LOGINS

    try:
        prev = read_bridge_state()
        now = time.time()
        keep_since = connected and bool(prev.get("connected")) and prev.get("since")
        since = prev.get("since") if keep_since else (now if connected else None)
        path = _state_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        # pid AND thread: two threads of one process writing at once would
        # otherwise share a temp name and replace each other's half-written file.
        tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
        state: dict[str, Any] = {
            "pid": os.getpid(), "connected": bool(connected),
            "since": since, "updated": now,
            "version": _running_version(),
            # Read by the save doors: one without it is told to restart.
            TAKES_SAVED_LOGINS: True,
        }
        # A relay refusal and "connected" cannot both be true, so a connect
        # drops one; a LOCAL refusal (the tools never loaded) is the fact a
        # connected bridge most needs to admit, so that one is kept.
        if refusal and (not connected or refusal in _REFUSALS_WHILE_CONNECTED):
            state["refusal"] = refusal
            if refusal_detail:
                state["refusal_detail"] = refusal_detail
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
        os.replace(tmp, path)
    except OSError:
        pass


def clear_bridge_state() -> None:
    """Remove the liveness file on shutdown (best-effort)."""
    with contextlib.suppress(OSError):
        os.unlink(_state_path())


# ---------------------------------------------------------------------------
# The account's answer, read by the home box
# ---------------------------------------------------------------------------
#
# Interface contracts only.  When this machine is signed in (``kiln signin``),
# the Kiln API may hold a person's answer about a print this machine asked
# about: the routes under ``/api/print-authority/`` are served by kiln-pro
# (https://kiln3d.com/pricing).  This section sends the fields named below
# and reads the fields named below — nothing else.  Whether an answer is
# given, and what it covers, is the server's to say.  Every call is short and
# never raises; "not signed in" and "the server did not answer" are both no
# answer, logged at debug, and the caller goes on down its own ladder.

_ACCOUNT_ROUTE = "/api/print-authority"
#: ``(connect, read)`` seconds.  A print start waits on these, so they are
#: short: a slow answer is no answer, and the ladder goes on without it.
_ACCOUNT_TIMEOUT_S = (3.0, 5.0)
#: The largest picture an ask may carry (the route's own limit, 200 KB).
PICTURE_MAX_BYTES = 200 * 1024
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
#: How long this process trusts its own memo of a live ask when the
#: server's answer carried no readable end.
_ASK_MEMO_FALLBACK_S = 60.0
#: How long the account holds an ask before it runs out (the route's own
#: ten minutes).  Anything the ask puts on the person's card must outlive it.
ASK_LIFETIME_S = 600.0


@dataclass(frozen=True)
class AccountAsk:
    """What ``POST /api/print-authority/pending`` said about one ask."""

    id: str = ""
    expires_at: float | None = None
    #: The server already held a live ask for these bytes on this printer.
    repeat: bool = False
    #: Whether a picture rode the post.
    picture_sent: bool = False
    #: ``False`` when this process answered from its own memo of a live
    #: ask and posted nothing.
    posted: bool = True
    #: The server's refusal code when it would not hold the ask
    #: (``""`` when it did).
    refused: str = ""
    #: The names of the card's fields the post carried (:class:`AskCard`,
    #: plus ``display_name`` and ``asked_from``), for the audit row.
    card_sent: tuple[str, ...] = ()
    #: How many of the person's devices the server alerts about a waiting
    #: ask, when it said: ``0`` is nobody has alerts on, ``None`` is a
    #: server that did not say — unknown, never worded as "none".
    alert_devices: int | None = None
    #: For an ask about one sliced plate, the id the server holds it by;
    #: ``""`` for any other ask, and when the server did not take it as one.
    plate_id: str = ""
    #: The sha256 of the picture bytes the post carried.
    shown_pixels_sha: str = ""


#: The bounds of the card's fields, the route's own.
_CARD_TEXT_MAX = 120
_CARD_ASKED_BY_MAX = 40
_CARD_MATERIAL_MAX = 24
_CARD_PRINT_TIME_MAX_S = 30 * 24 * 3600
_CARD_FILAMENT_MAX_G = 10_000.0
_CARD_PRINTER_STATES = frozenset({"ready", "busy", "offline"})
_CARD_ASKED_FROM = frozenset({"mac", "windows", "linux"})
#: The most reasons a part's check carries, and the bounds of its figures.
_CARD_CHECK_REASONS_MAX = 4
_CARD_BRIM_MAX_MM = 50
_CARD_WALL_MAX_MM = 20.0
_CARD_FUSED_PAIRS_MAX = 10_000


def _card_text(value: Any) -> str:
    """*value* as one line of text for the card: whitespace and anything
    unprintable folded to single spaces, trimmed, or ``""``."""
    if not isinstance(value, str):
        return ""
    import unicodedata

    return " ".join("".join(" " if unicodedata.category(c) == "Cc" else c for c in value).split())


def _fits(text: str, limit: int) -> str:
    """*text* no longer than *limit* characters: as it is when it fits,
    else cut on the last word that fits and marked with an ellipsis."""
    if len(text) <= limit:
        return text
    cut = text[: limit - 1].rstrip()
    head, _, _tail = cut.rpartition(" ")
    return (head if len(head) >= limit // 2 else cut) + "…"


@dataclass(frozen=True)
class AskCard:
    """What the person's card says about a print, beside the fields that
    bind their yes to it: the printer in their words, which app asked, what
    yes costs, where the printer stands, and a stage to turn the part over
    on.  Shown, never decided by: nothing here changes whether the ask is
    held or what a yes covers.

    Every field is optional and sent only when it carries a value inside
    the route's bounds (:meth:`fields`); an unknown is left out rather than
    sent as a guess.
    """

    #: How the person calls the printer ("Bambu Lab A1"), never Kiln's alias.
    printer_label: str = ""
    #: The app that asked, as a person calls it ("Claude").
    asked_by: str = ""
    #: The whole print's time, as the print file's slicer wrote it.
    print_time_s: int | None = None
    #: The filament the print file uses, in grams.
    filament_g: float | None = None
    #: What that filament is ("PLA", "PLA + PETG").
    material: str = ""
    #: ``ready``, ``busy`` or ``offline``, read from the printer just now.
    printer_state: str = ""
    #: The hosted stage's link for the print file's own bytes.
    stage_url: str = ""
    #: The checked facts of what the print itself is
    #: (:func:`kiln.print_consent.what_the_print_states`): the account's
    #: server says each row from them in the words every door uses, and
    #: never takes a row's text from the ask.  ``part_check`` is the
    #: printability verdict's check as ids and figures
    #: (:func:`kiln.printability.check_reasons`), never its sentence.
    facts: Mapping[str, Any] | None = None
    #: The question about the bed (:func:`bed_to_ask_about`), for a print that
    #: starts on an empty one.  The account's server words it.
    bed: Mapping[str, Any] | None = None

    def fields(self) -> dict[str, Any]:
        """The fields to send: each one present only when it holds a value
        the route accepts.  Text is trimmed to one line; a name too long is
        cut with an ellipsis, while a figure or a word out of bounds is left
        out, because cutting it would make it say something else."""
        out: dict[str, Any] = {}
        label = _fits(_card_text(self.printer_label), _CARD_TEXT_MAX)
        if label:
            out["printer_label"] = label
        asked_by = _card_text(self.asked_by)
        if asked_by and len(asked_by) <= _CARD_ASKED_BY_MAX:
            out["asked_by"] = asked_by
        seconds = self.print_time_s
        if isinstance(seconds, int) and not isinstance(seconds, bool) and 1 <= seconds <= _CARD_PRINT_TIME_MAX_S:
            out["print_time_s"] = seconds
        grams = self.filament_g
        if (
            isinstance(grams, (int, float)) and not isinstance(grams, bool)
            and 0 < grams <= _CARD_FILAMENT_MAX_G
        ):
            out["filament_g"] = round(float(grams), 2)
        # The material said as every approval says one: filament types
        # (``PLA + PETG`` for several), else nothing
        # (:func:`kiln.print_consent.facts_material`).
        from kiln.print_consent import facts_material

        parts = self.material.split(" + ") if isinstance(self.material, str) else []
        kept = [facts_material(part) for part in parts]
        material = " + ".join(kept) if kept and all(kept) else ""
        if material and len(material) <= _CARD_MATERIAL_MAX:
            out["material"] = material
        if self.printer_state in _CARD_PRINTER_STATES:
            out["printer_state"] = self.printer_state
        url = self.stage_url if isinstance(self.stage_url, str) else ""
        if url.startswith(("https://", "http://")) and not any(c.isspace() for c in url):
            out["stage_url"] = url
        facts = self.facts if isinstance(self.facts, Mapping) else {}
        # Each owner's word is always sent, with its facts when they check
        # and its plain facts when they do not: the word holds the print on
        # the card too.  Colors only when its facts check.
        from kiln.experimental_print import word_facts
        from kiln.maker_slicer_notes import colors_row

        words = facts.get("owner_words")
        if isinstance(words, Mapping):
            sent = {word: word_facts(word, said) for word, said in words.items()}
            sent = {word: said for word, said in sent.items() if said is not None}
            if sent:
                out["owner_words"] = sent
        colors = facts.get("colours")  # spelling-ok: wire key
        if isinstance(colors, Mapping) and colors_row(colors):
            out["colours"] = dict(colors)  # spelling-ok: wire key
        check = _part_check_fact(facts.get("part_check"))
        if check:
            out["part_check"] = check
        if isinstance(self.bed, Mapping) and self.bed.get("ref"):
            out[BED_QUESTION] = dict(self.bed)
        return out


def _card_figure(value: Any, high: float, *, whole: bool = False) -> bool:
    """Whether *value* is a number above zero and at most *high* (a whole
    number when *whole*): never a bool, never NaN."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    if whole and not isinstance(value, int):
        return False
    return 0 < value <= high


#: The figures each reason of a part's check may carry
#: (:func:`kiln.printability.check_reasons`), each with the test it must pass.
_CHECK_FIGURES: dict[str, dict[str, Callable[[Any], bool]]] = {
    "open_surface": {},
    "comes_off_bed": {
        "hold": lambda v: v in ("brim", "raft", "glue"),
        "brim_mm": lambda v: _card_figure(v, _CARD_BRIM_MAX_MM, whole=True),
    },
    "walls_left_out": {
        "thinnest_mm": lambda v: _card_figure(v, _CARD_WALL_MAX_MM),
        "general_mm": lambda v: _card_figure(v, _CARD_WALL_MAX_MM),
    },
    "parts_may_fuse": {
        "nearest_mm": lambda v: _card_figure(v, _moving_gap_floor_mm()),
        "pairs": lambda v: _card_figure(v, _CARD_FUSED_PAIRS_MAX, whole=True),
    },
    "other": {},
}


def _moving_gap_floor_mm() -> float:
    """The gap under which a pair may print stuck together, the bound a
    ``parts_may_fuse`` figure stays under (:func:`kiln.assembly.moving_gap_floor_mm`)."""
    from kiln.assembly import moving_gap_floor_mm

    return moving_gap_floor_mm()


def _part_check_fact(value: Any) -> dict[str, Any] | None:
    """The printability verdict's check of the part as the card is sent it:
    ``{"verdict": "check", "reasons": [...]}``, each reason an id from
    :data:`kiln.printability.CHECK_REASONS` with only the figures its id
    takes (:data:`_CHECK_FIGURES`), each in bounds.  No text leaves with it.
    ``None`` for anything else, whole: a reason Kiln does not name, a figure
    out of bounds, or a field no reason takes."""
    try:
        from kiln.printability import CHECK_REASONS
    except Exception:  # noqa: BLE001 -- no vocabulary to send in: nothing is sent
        return None
    if not isinstance(value, Mapping) or set(value) != {"verdict", "reasons"} or value["verdict"] != "check":
        return None
    reasons = value["reasons"]
    if not isinstance(reasons, list) or not 0 < len(reasons) <= _CARD_CHECK_REASONS_MAX:
        return None
    sent: list[dict[str, Any]] = []
    for reason in reasons:
        rid = reason.get("id") if isinstance(reason, Mapping) else None
        if not isinstance(rid, str) or rid not in CHECK_REASONS or rid not in _CHECK_FIGURES:
            return None
        figures = {k: v for k, v in reason.items() if k != "id"}
        takes = _CHECK_FIGURES[rid]
        if any(k not in takes or not takes[k](v) for k, v in figures.items()):
            return None
        sent.append({"id": rid, **figures})
    return {"verdict": "check", "reasons": sent}


def asked_from(platform: str | None = None) -> str:
    """The kind of computer an ask comes from, as the card names it —
    ``mac``, ``windows`` or ``linux`` — or ``""`` for anything else.
    *platform* is ``sys.platform`` unless given."""
    import sys

    word = str(sys.platform if platform is None else platform).lower()
    if word == "darwin":
        return "mac"
    if word.startswith(("win32", "cygwin", "msys")):
        return "windows"
    if word.startswith("linux"):
        return "linux"
    return ""


@dataclass(frozen=True)
class AccountAnswer:
    """``GET /api/print-authority/may-i-print``, in the fields read here."""

    allowed: bool
    #: ``authority.kind`` — ``"approval"``, ``"machine_window"`` or
    #: ``"machine_always"`` when allowed.
    kind: str = ""
    id: str = ""
    grantor: str = ""
    expires_at: float | None = None
    via: str = ""
    #: ``authority.issued_at_epoch`` — when the person gave it.
    issued_at: float | None = None
    #: ``pending.id`` / ``pending.state`` — the newest ask for these bytes
    #: on this printer, when the server has one.
    pending_id: str = ""
    pending_state: str = ""
    #: ``authority.printers`` — the printers a standing permission names, or
    #: ``"fleet"``; ``None`` when the server does not say.
    printers: tuple[str, ...] | str | None = None


_ask_lock = threading.Lock()
#: ``{(file_sha256, printer): AccountAsk}`` — the live asks this process
#: posted, so a start retried every few seconds does not post again.
_asks: dict[tuple[str, str], AccountAsk] = {}


def _ask_key(file_sha256: str, printer_name: str) -> tuple[str, str]:
    return str(file_sha256 or "").strip().lower(), str(printer_name or "").strip().lower()


def live_ask(file_sha256: str, printer_name: str) -> AccountAsk | None:
    """The ask this process posted for these bytes on this printer, while
    it is live."""
    key = _ask_key(file_sha256, printer_name)
    with _ask_lock:
        ask = _asks.get(key)
        if ask is not None and ask.expires_at is not None and ask.expires_at <= time.time():
            _asks.pop(key, None)
            return None
        return ask


def forget_ask(file_sha256: str, printer_name: str) -> None:
    """Drop this process's memo of an ask — it was answered, or it ran out."""
    with _ask_lock:
        _asks.pop(_ask_key(file_sha256, printer_name), None)


def holds_an_ask(printer_name: str) -> bool:
    """Whether this process holds a live ask for any file on this printer —
    the cheap check before hashing a file to find which."""
    printer = _ask_key("", printer_name)[1]
    now = time.time()
    with _ask_lock:
        return any(
            key[1] == printer and (ask.expires_at is None or ask.expires_at > now)
            for key, ask in _asks.items()
        )


def _reset_asks_for_tests() -> None:
    with _ask_lock:
        _asks.clear()


def _api_base() -> str:
    return (os.environ.get("KILN_API_URL") or _DEFAULT_API_URL).rstrip("/")


def account_bearer() -> str:
    """The signed-in person's session bearer (``kiln signin`` / ``kiln
    pair``), or ``""``.  The ask and the answer are a person's.  Never
    raises."""
    try:
        from kiln.auth_session import resolve_session_bearer

        return resolve_session_bearer().token.strip()
    except Exception:  # noqa: BLE001 — auth trouble is no bearer
        logger.debug("account: session bearer unresolved", exc_info=True)
        return ""


def account_signed_out() -> bool:
    """Whether this machine has no sign-in the account door could use — so
    ``kiln signin`` is the thing to suggest.  No network: a session that can
    renew itself counts as signed in (whether it renews is the next call's
    to find out), and any other session is judged by
    :func:`kiln.auth_session.resolve_session_bearer`, which touches the
    network only to renew."""
    try:
        from kiln.auth_session import _read_tokens, resolve_session_bearer

        stored = _read_tokens()
        if str(stored.get("access_token") or "").strip() and str(stored.get("refresh_token") or "").strip():
            return False
        return not resolve_session_bearer().token.strip()
    except Exception:  # noqa: BLE001 — unreadable auth is no sign-in
        return True


def _epoch(value: Any) -> float | None:
    """A time the server sent — epoch seconds or ISO 8601 — as epoch."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value or "").strip()
    if not text:
        return None
    with contextlib.suppress(ValueError):
        return float(text)
    try:
        from datetime import datetime, timezone

        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


#: The header that names this machine to the account routes: the same id
#: an ask carries as ``machine_fingerprint``.  A window a person opens for
#: "this machine" is granted to that id, so a read that does not carry it
#: is a read from no machine in particular, and is answered as one.
_MACHINE_HEADER = "X-Kiln-Heartbeat-Device"


def _machine_id() -> str:
    """This install's device id, or ``""``.  Never raises."""
    try:
        from kiln.device import get_device_fingerprint

        return str(get_device_fingerprint() or "").strip()
    except Exception:  # noqa: BLE001 — a header is never worth failing a request over
        return ""


def _account_call(method: str, path: str, bearer: str, **kwargs: Any) -> tuple[int, dict[str, Any]] | None:
    """One request to the account routes: ``(status, body)``, or ``None``
    when the server could not be reached.  Carries the bearer and the
    machine's id (:data:`_MACHINE_HEADER`).  Never raises."""
    import requests

    headers = client_headers({"Authorization": f"Bearer {bearer}"})
    machine = _machine_id()
    if machine:
        headers[_MACHINE_HEADER] = machine
    try:
        resp = requests.request(
            method, f"{_api_base()}{_ACCOUNT_ROUTE}{path}",
            headers=headers, timeout=_ACCOUNT_TIMEOUT_S, **kwargs,
        )
    except Exception as exc:  # noqa: BLE001 — offline, DNS, TLS, a timeout
        logger.debug("account: %s %s unreachable: %s", method, path, type(exc).__name__)
        return None
    try:
        body = resp.json()
    except ValueError:
        body = {}
    return resp.status_code, body if isinstance(body, dict) else {}


def picture_for_ask(path: str | None) -> bytes | None:
    """The still at *path* as PNG bytes no larger than
    :data:`PICTURE_MAX_BYTES` — as it is when it fits, else shrunk with
    Pillow — or ``None``.  The ask binds the person's yes to these exact
    bytes, so whatever is returned here is what is hashed and sent."""
    if not path:
        return None
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
    except OSError:
        return None
    if raw[:8] == _PNG_MAGIC and len(raw) <= PICTURE_MAX_BYTES:
        return raw
    try:
        import io

        from PIL import Image

        with Image.open(io.BytesIO(raw)) as src:
            image = src.convert("RGBA") if src.mode not in ("RGB", "RGBA") else src.copy()
        for side in (800, 640, 480, 360, 240):
            smaller = image.copy()
            smaller.thumbnail((side, side))
            buf = io.BytesIO()
            smaller.save(buf, format="PNG", optimize=True)
            data = buf.getvalue()
            if len(data) <= PICTURE_MAX_BYTES:
                return data
    except Exception:  # noqa: BLE001 — a picture that cannot be read is no picture
        logger.debug("account: picture %s not usable", path, exc_info=True)
    return None


def _observe_in_background(api: str, bearer: str, nonce: str) -> None:
    """:func:`observe_addresses` off to the side: the print start that
    posted the ask never waits on it."""
    threading.Thread(
        target=observe_addresses, args=(api, bearer, nonce), name="kiln-ask-observe", daemon=True,
    ).start()


def ask_the_account(
    *, file_sha256: str, file_name: str, printer_name: str, picture_path: str | None, shown_door: str,
    card: AskCard | None = None, local_path: str = "", copies: tuple[int, int] = (1, 1),
    sliced_plate: Mapping[str, Any] | None = None, named: str = "",
) -> AccountAsk | None:
    """``POST /api/print-authority/pending``: ask the signed-in account
    about this print, once while an ask is live.

    Sends ``file_sha256``, ``file_name``, ``printer_name``,
    ``shown_pixels_sha`` (the sha256 of the picture bytes sent, or ``""``),
    ``shown_door``, ``picture_png_b64`` (``""`` when there is none),
    ``machine_fingerprint`` (this install's heartbeat device) and
    ``observe_nonce``; and, for the person's card, ``display_name`` (the
    file as a person names it, :func:`kiln.print_consent.display_name`, read
    from *local_path*, this computer's copy of the file, when there is one,
    with *copies* of it said first, :data:`kiln.print_consent.Copies`),
    ``asked_from`` (:func:`asked_from`) and whichever of *card*'s fields
    hold a value (:meth:`AskCard.fields`) — a field with nothing honest to
    say is left out.  *named* is what the print is called when the caller
    knows it; it is only ever shown.  Reads ``pending.id``, ``pending.expires_at`` and
    ``pending.repeat``.  After a held ask the machine is shown to the relay
    with the nonce (:func:`observe_addresses`).

    With *sliced_plate* the ask is for that one sliced plate and its spools:
    it is sent with the id that names it (:func:`kiln.waiting_plate.plate_id`),
    and never without a picture.  The answer's ``plate_id`` is empty when the
    server did not take it as such an ask.

    ``None`` when there is nobody to ask for or the server did not answer;
    an :class:`AccountAsk` with ``refused`` set when it answered with a
    refusal.  Never raises.
    """
    if not file_sha256 or not printer_name:
        return None
    memo = live_ask(file_sha256, printer_name)
    if memo is not None:
        return AccountAsk(
            id=memo.id, expires_at=memo.expires_at, repeat=True, picture_sent=memo.picture_sent, posted=False,
            alert_devices=memo.alert_devices,
        )
    bearer = account_bearer()
    if not bearer:
        return None
    try:
        from kiln.device import get_device_fingerprint

        machine = str(get_device_fingerprint() or "").strip()
    except Exception:  # noqa: BLE001
        machine = ""
    if not machine:
        logger.debug("account: no machine fingerprint on this install; nothing asked")
        return None
    import base64
    import hashlib
    import secrets

    from kiln.print_consent import ONE_COPY, display_name, several_of

    picture = picture_for_ask(picture_path)
    if sliced_plate is not None and picture is None:
        return None
    nonce = secrets.token_urlsafe(18)
    body = {
        "file_sha256": str(file_sha256).lower(),
        "file_name": os.path.basename(str(file_name or "")),
        "printer_name": printer_name,
        "shown_pixels_sha": hashlib.sha256(picture).hexdigest() if picture else "",
        "shown_door": shown_door or "",
        "picture_png_b64": base64.b64encode(picture).decode("ascii") if picture else "",
        "machine_fingerprint": machine,
        "observe_nonce": nonce,
    }
    extra: dict[str, Any] = {}
    # An ask for several copies goes by a name of its own, not the file's hash.
    named = named or display_name(str(local_path or file_name or ""), file_sha256=str(file_sha256) if copies == ONE_COPY else "")
    shown = _fits(_card_text(several_of(named, copies)), _CARD_TEXT_MAX)
    if shown:
        extra["display_name"] = shown
    where = asked_from()
    if where in _CARD_ASKED_FROM:
        extra["asked_from"] = where
    with contextlib.suppress(Exception):  # a card that cannot be read is a plainer card
        extra.update((card or AskCard()).fields())
    asked_as = ""
    if sliced_plate is not None:
        from kiln.waiting_plate import plate_id

        asked_as = plate_id(
            file_sha256=body["file_sha256"], picture_sha256=body["shown_pixels_sha"], printer_name=printer_name,
            sliced_plate=sliced_plate,
        )
        extra["sliced_plate"] = {**sliced_plate, "id": asked_as}
    body.update(extra)
    answered = _account_call("POST", "/pending", bearer, json=body)
    if answered is None:
        return None
    status, data = answered
    held = data.get("pending") if isinstance(data.get("pending"), dict) else {}
    if not (200 <= status < 300) or not str(held.get("id") or ""):
        code = read_refusal(data).code or f"http_{status}"
        logger.debug("account: ask not held (%s)", code)
        return AccountAsk(picture_sent=picture is not None, refused=code, card_sent=tuple(sorted(extra)))
    expires_at = _epoch(held.get("expires_at"))
    ask = AccountAsk(
        id=str(held["id"]),
        expires_at=expires_at if expires_at is not None else time.time() + _ASK_MEMO_FALLBACK_S,
        repeat=bool(held.get("repeat")),
        picture_sent=picture is not None,
        card_sent=tuple(sorted(extra)),
        alert_devices=_device_count(held.get("alert_devices")),
        plate_id=asked_as if asked_as and held.get("plate_id") == asked_as else "",
        shown_pixels_sha=body["shown_pixels_sha"],
    )
    with _ask_lock:
        _asks[_ask_key(file_sha256, printer_name)] = ask
    with contextlib.suppress(Exception):
        _observe_in_background(_api_base(), bearer, nonce)
    return ask


def _device_count(value: Any) -> int | None:
    """The server's ``alert_devices`` as a count, or ``None`` when it sent
    none or something that is not one (a bool is not a count)."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def withdraw_ask(file_sha256: str, printer_name: str) -> tuple[str, bool] | None:
    """``POST /api/print-authority/pending/{id}/withdraw`` for the ask this
    process posted about these bytes on this printer: another door
    answered the print.  ``(id, withdrawn)``, or ``None`` when this process
    holds no such ask.  The memo is dropped either way — an ask the server
    would not withdraw runs out on its own.  Never raises."""
    ask = live_ask(file_sha256, printer_name)
    if ask is None:
        return None
    forget_ask(file_sha256, printer_name)
    bearer = account_bearer()
    if not bearer:
        return ask.id, False
    from urllib.parse import quote

    answered = _account_call("POST", f"/pending/{quote(ask.id, safe='')}/withdraw", bearer, json={})
    if answered is None:
        return ask.id, False
    status, data = answered
    if not (200 <= status < 300):
        logger.debug("account: withdraw answered %s (%s)", status, read_refusal(data).code)
        return ask.id, False
    return ask.id, True


def read_the_account(*, file_sha256: str, printer_name: str) -> AccountAnswer | None:
    """``GET /api/print-authority/may-i-print?printer_name=&file_hash=``.

    Reads ``allowed``; ``authority.kind``, ``.id``, ``.grantor``,
    ``.expires_at`` and ``.via``; and ``pending.id`` / ``pending.state``.
    ``None`` when not signed in or the server did not answer.  Never
    raises."""
    if not file_sha256 or not printer_name:
        return None
    bearer = account_bearer()
    if not bearer:
        return None
    answered = _account_call(
        "GET", "/may-i-print", bearer,
        params={"printer_name": printer_name, "file_hash": str(file_sha256).lower()},
    )
    if answered is None:
        return None
    status, data = answered
    if not (200 <= status < 300):
        logger.debug("account: may-i-print answered %s (%s)", status, read_refusal(data).code)
        return None
    authority = data.get("authority") if isinstance(data.get("authority"), dict) else {}
    pending = data.get("pending") if isinstance(data.get("pending"), dict) else {}
    return AccountAnswer(
        allowed=data.get("allowed") is True,
        kind=str(authority.get("kind") or ""),
        id=str(authority.get("id") or ""),
        grantor=str(authority.get("grantor") or ""),
        expires_at=_epoch(authority.get("expires_at")),
        via=str(authority.get("via") or ""),
        issued_at=float(issued) if isinstance((issued := authority.get("issued_at_epoch")), (int, float)) else None,
        pending_id=str(pending.get("id") or ""),
        pending_state=str(pending.get("state") or ""),
        printers=_printers_named(authority.get("printers")),
    )


def _printers_named(said: Any) -> tuple[str, ...] | str | None:
    from kiln.print_consent import SCOPE_FLEET

    if said == SCOPE_FLEET:
        return SCOPE_FLEET
    names = tuple(str(p) for p in said if str(p).strip()) if isinstance(said, (list, tuple)) else ()
    return names or None


#: ``authority.kind`` for always allow turned on from the account page: a
#: standing yes for this machine on one printer, with no end.
KIND_MACHINE_ALWAYS = "machine_always"


def read_always_allow(printer_name: str) -> AccountAnswer | None:
    """``GET /api/print-authority/may-i-print?printer_name=`` with no file:
    whether the account holds a standing yes for this machine on this
    printer.  Reads the same fields :func:`read_the_account` reads.
    ``None`` when not signed in or the server did not answer.  Never
    raises."""
    if not printer_name:
        return None
    bearer = account_bearer()
    if not bearer:
        return None
    answered = _account_call("GET", "/may-i-print", bearer, params={"printer_name": printer_name})
    if answered is None:
        return None
    status, data = answered
    if not (200 <= status < 300):
        return None
    authority = data.get("authority") if isinstance(data.get("authority"), dict) else {}
    return AccountAnswer(
        allowed=data.get("allowed") is True,
        kind=str(authority.get("kind") or ""),
        id=str(authority.get("id") or ""),
        grantor=str(authority.get("grantor") or ""),
        via=str(authority.get("via") or ""),
        issued_at=float(issued) if isinstance((issued := authority.get("issued_at_epoch")), (int, float)) else None,
    )


def always_allow_grants() -> list[dict[str, Any]] | None:
    """``GET /api/print-authority/delegations``, kept to the live
    always-allow grants made to THIS machine: each ``{"id", "printer",
    "grantor", "issued_at"}``.  Reads ``delegations[].id``, ``.always``,
    ``.live``, ``.grantee``, ``.printers``, ``.grantor`` and
    ``.issued_at_epoch``.  ``None`` when not signed in or the server did
    not answer — which is not the same as an empty list.  Never raises."""
    bearer = account_bearer()
    machine = _machine_id()
    if not bearer or not machine:
        return None
    answered = _account_call("GET", "/delegations", bearer)
    if answered is None:
        return None
    status, data = answered
    rows = data.get("delegations")
    if not (200 <= status < 300) or not isinstance(rows, list):
        return None
    mine: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict) or row.get("always") is not True or row.get("live") is not True:
            continue
        printers = row.get("printers")
        if str(row.get("grantee") or "") != f"machine:{machine.lower()}":
            continue
        if not (isinstance(printers, list) and len(printers) == 1 and str(printers[0]).strip()):
            continue
        issued = row.get("issued_at_epoch")
        mine.append({
            "id": str(row.get("id") or ""), "printer": str(printers[0]).strip(),
            "grantor": str(row.get("grantor") or ""),
            "issued_at": float(issued) if isinstance(issued, (int, float)) else None,
        })
    return [g for g in mine if g["id"]]


def delegations_naming(printer_name: str) -> list[dict[str, Any]] | None:
    """The account's LIVE delegations (not always allow) whose printer list
    names *printer_name*, in any case: each ``{"id", "agent", "until"}``.
    A fleet-wide delegation names no printer and is not listed.  ``None``
    when not signed in or the server did not answer, which is not an empty
    list.  Never raises."""
    bearer = account_bearer()
    wanted = str(printer_name or "").strip().lower()
    if not bearer or not wanted:
        return None
    answered = _account_call("GET", "/delegations", bearer)
    if answered is None:
        return None
    status, data = answered
    rows = data.get("delegations")
    if not (200 <= status < 300) or not isinstance(rows, list):
        return None
    out: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict) or row.get("live") is not True or row.get("always") is True:
            continue
        printers = row.get("printers")
        if not isinstance(printers, list) or wanted not in {str(p).strip().lower() for p in printers}:
            continue
        until = row.get("until_epoch")
        out.append({
            "id": str(row.get("id") or ""),
            "agent": str(row.get("grantee_label") or row.get("grantee") or "an agent"),
            "until": float(until) if isinstance(until, (int, float)) else None,
        })
    return [d for d in out if d["id"]]


def rename_on_account(old_name: str, new_name: str) -> tuple[bool, str] | None:
    """``POST /api/printers/rename``: the account's records kept under
    this printer's name (what its nozzle and blade are) follow the new
    name.  ``(True, "")`` when done, ``(False, why)`` when the account
    refused (the new name already has records there), ``None`` when not
    signed in or the server did not answer.  Never raises."""
    bearer = account_bearer()
    if not bearer:
        return None
    import requests

    try:
        resp = requests.post(
            f"{_api_base()}/api/printers/rename",
            headers=client_headers({"Authorization": f"Bearer {bearer}"}),
            json={"old_name": old_name, "new_name": new_name},
            timeout=_ACCOUNT_TIMEOUT_S,
        )
    except Exception as exc:  # noqa: BLE001 — offline, DNS, TLS, a timeout
        logger.debug("account: printers/rename unreachable: %s", type(exc).__name__)
        return None
    try:
        body = resp.json()
    except ValueError:
        body = {}
    body = body if isinstance(body, dict) else {}
    if 200 <= resp.status_code < 300 and body.get("success") is not False:
        return True, ""
    if resp.status_code >= 500:
        return None
    return False, read_refusal(body).words(f"the account answered {resp.status_code}")


def revoke_on_account(grant_id: str, *, reason: str = "") -> bool:
    """``POST /api/print-authority/delegations/{id}/revoke`` with
    ``reason``: this machine is closing a standing yes the account holds.
    True when the server closed it, or says it was already closed or is
    not there; False when it could not be told.  Never raises."""
    if not grant_id:
        return True
    bearer = account_bearer()
    if not bearer:
        return False
    from urllib.parse import quote

    answered = _account_call(
        "POST", f"/delegations/{quote(str(grant_id), safe='')}/revoke", bearer,
        json={"reason": reason} if reason else {},
    )
    if answered is None:
        return False
    status, data = answered
    return 200 <= status < 300 or read_refusal(data).code in ("delegation_revoked", "delegation_unknown")


def record_start(*, authority_id: str, kind: str, file_sha256: str, printer_name: str) -> bool | str:
    """``POST /api/print-authority/record-start`` with ``authority_id``,
    ``kind``, ``file_sha256`` and ``printer_name``: this machine is starting
    the print that answer covers.  Truthy only when the server said so (a 2xx
    carrying ``event``): the id of the start record it made when the answer
    names a well-formed one (:func:`kiln.print_consent.as_start_event_id`),
    else ``True``.  ``False`` otherwise.  Never raises."""
    if not authority_id:
        return False
    bearer = account_bearer()
    if not bearer:
        return False
    answered = _account_call(
        "POST", "/record-start", bearer,
        json={
            "authority_id": authority_id, "kind": kind,
            "file_sha256": str(file_sha256).lower(), "printer_name": printer_name,
        },
    )
    if answered is None:
        return False
    status, data = answered
    if not (200 <= status < 300) or not isinstance(data.get("event"), dict):
        logger.debug("account: record-start answered %s (%s)", status, read_refusal(data).code)
        return False
    from kiln.print_consent import as_start_event_id

    return as_start_event_id(data["event"].get("id")) or True


def confirm_on_screen(challenge_id: str) -> tuple[bool, str, str]:
    """``POST /api/print-authority/approve/confirm-on-screen``: the person
    typed the code this machine showed for the servers' request
    *challenge_id* (a yes to an order or to making a design public).
    ``(True, "", "")`` when the servers recorded the yes; else ``(False,
    code, sentence)`` with the servers' own words, or ``"offline"`` /
    ``"signed_out"`` and no sentence.  Never raises."""
    if not challenge_id:
        return False, "challenge_unknown", ""
    bearer = account_bearer()
    if not bearer:
        return False, "signed_out", ""
    answered = _account_call("POST", "/approve/confirm-on-screen", bearer, json={"challenge_id": challenge_id})
    if answered is None:
        return False, "offline", ""
    status, data = answered
    if 200 <= status < 300 and isinstance(data.get("approval"), dict):
        return True, "", ""
    refusal = read_refusal(data)
    return False, refusal.code or f"http_{status}", refusal.said


def alert_hardware(
    *, moment: dict[str, Any], printer_name: str, printer_model: str = "", job_name: str = "",
) -> tuple[str, int | None]:
    """``POST /api/print-authority/hardware-alert``: tell the signed-in
    person's devices about one moment of a print's hardware plan (a stop
    coming up, the stop itself, a stop gone past, the finished print).

    Sends ``stage``, ``insert``, ``before_layer``, ``z_mm``,
    ``minutes_to_stop``, ``stop``, ``of``, ``printer_name``,
    ``printer_model`` and ``job_name``; reads ``alert_devices``.  The server
    words the alert and decides whether this account gets one.  Returns
    ``("sent", devices)``, ``("refused", None)`` when the server said no,
    ``("signed_out", None)`` with no sign-in to send under, or
    ``("unanswered", None)``.  Never raises.
    """
    bearer = account_bearer()
    if not bearer:
        return "signed_out", None
    stage = str(moment.get("stage") or "")
    insert = moment.get("insert")
    if stage == "after_print":
        insert = " and ".join(
            str(step.get("spoken") or step.get("item") or "") for step in moment.get("after_print") or ()
        )
    body = {
        "stage": stage,
        "insert": _fits(_card_text(insert), 200),
        "before_layer": moment.get("before_layer"),
        "z_mm": moment.get("z_mm"),
        "minutes_to_stop": moment.get("minutes_to_stop"),
        "stop": moment.get("stop"),
        "of": moment.get("of"),
        "printer_name": _fits(_card_text(printer_name), 80),
        "printer_model": _fits(_card_text(printer_model), 80),
        "job_name": _fits(_card_text(job_name), 120),
    }
    answered = _account_call("POST", "/hardware-alert", bearer, json=body)
    if answered is None:
        return "unanswered", None
    status, data = answered
    if not (200 <= status < 300):
        logger.debug("account: hardware-alert answered %s (%s)", status, read_refusal(data).code)
        return ("refused" if 400 <= status < 500 else "unanswered"), None
    return "sent", _device_count(data.get("alert_devices"))


def _start_stranded_cooldown_watch() -> threading.Event:
    """The bridge is a long-running process on the printer's own machine, so
    it carries the same background check as the MCP server: a cool-down a
    stopped Kiln process left with the part fan on is taken over here, not
    from the ``printer_status`` reads the browser polls (a read sends
    nothing).  A check that cannot start never stops the bridge."""
    try:
        from kiln import server as _server
        from kiln.printers.routine_ledger import start_stranded_watch

        _server.ensure_runtime_config()
        return start_stranded_watch(_server._stranded_cooldown_adapters)
    except Exception:  # noqa: BLE001
        logger.debug("stranded cool-down check not started", exc_info=True)
        return threading.Event()


#: How long after its start the bridge first asks whether its Kiln is still
#: accepted, so a bridge that has just started is connected before it looks.
_SELF_UPDATE_FIRST_S = 90.0


def _restart_from_outside() -> None:
    """Start this bridge again on the Kiln now on disk, the way
    ``kiln bridge restart`` does, from a process of its own: the restart
    ends this one."""
    import subprocess
    import sys

    from kiln import run_program

    run_program.Popen(  # noqa: S603 — this Python, Kiln's own command
        [sys.executable, "-m", "kiln", "bridge", "restart"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def _self_update_loop(stop: threading.Event) -> None:
    from kiln import auto_update

    wait = _SELF_UPDATE_FIRST_S
    while not stop.wait(wait):
        wait = auto_update.BRIDGE_TICK_S
        if auto_update.bridge_tick(restart=_restart_from_outside) == auto_update.DONE:
            return


def _start_self_update_watch() -> threading.Event:
    """A bridge whose Kiln the servers no longer accept updates itself and
    starts again, once nothing is printing (:mod:`kiln.auto_update`).  A web
    customer's bridge has no chat to say it in, so it looks on its own."""
    stop = threading.Event()
    try:
        threading.Thread(target=_self_update_loop, args=(stop,), name="kiln-bridge-self-update", daemon=True).start()
    except Exception:  # noqa: BLE001 — the bridge runs without it
        logger.debug("bridge self-update watch not started", exc_info=True)
    return stop


def run_bridge() -> None:
    """Blocking entry point: ``python -m kiln.bridge_client``.

    Nothing heavy runs before the dial: the tools and the stranded cool-down
    watch (which needs them) start from the client's warm-up thread once the
    socket is up.  launchd and systemd run this entry point directly.
    """
    logging.basicConfig(level=logging.INFO)
    client = BridgeClient()
    _start_self_update_watch()
    try:
        asyncio.run(client.run())
    finally:
        if client._stranded_watch is not None:
            client._stranded_watch.set()
        clear_bridge_state()


if __name__ == "__main__":
    run_bridge()
