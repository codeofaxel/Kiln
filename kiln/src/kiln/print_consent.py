"""Who approved this print, and for what.

Kiln has always had a consent gate on printing, and it has always been the
same shape: the server hands the agent a token and trusts the agent to have
shown a human something first.  ``issue_preview_token`` proves a preview was
RENDERED for a file.  It cannot prove anyone saw it.  The agent is both the
one who asks and the one who reports the answer, so an agent that renders a
preview, pockets the token and shows nobody sails straight through.  The
fulfillment path has the same shape with two tokens instead of one.

MCP elicitation moves the asking to the client: the server poses the
question, the host draws it, the person answers, and the agent is not
holding the pen.  That is the half the token could never cover.

This module is the record of such an answer.  Three rules shape it:

* **A consent is about one print.**  A record that says only "approved"
  authorizes the next print too.  It carries the machine and the file, and
  ``matches()`` refuses anything else — the same discipline the fulfillment
  tokens use when they bind to a quote and a shipping option.
* **It lives exactly as long as the call it belongs to.**  A ContextVar set
  by the tool-call wrapper and reset in its ``finally``, so consent cannot
  outlive the request that obtained it or leak into a later one.
* **"Not asked" is never "approved".**  Every path that fails to reach a
  human — no session, a host that cannot elicit, a transport error — leaves
  no record, and the caller falls back to the token gate it would have used
  before this existed.

What this deliberately does NOT claim: form-mode elicitation carries text
and a flat schema, so the question names the file, it does not show the
model.  The honest reading of an approval here is "a person was asked about
this file and said yes", not "a person looked at the geometry".  Showing the
render needs URL-mode elicitation, which is a different rung and not built.
That is why the gate needs BOTH facts — a preview token (a door recorded
that the file was shown) and a consent (a person said go) — and neither
alone starts a print.

Where a yes can come from, graded by who is holding the pen:

* **Grade A** — the host drew the dialog (``user_elicited``), or the
  hosted server's account approval (``hosted_account_approval``, a hook
  kiln-pro fills; public Kiln ships no implementation), or a delegation
  that account granted to a named agent for a bounded window
  (``hosted_delegation``, the same hook).  A delegation is the hosted
  twin of the standing window below: a person opened it on purpose, it
  names its printers and its end, and the agent printing under it is
  recorded as itself — ``agent:<id> under account:<id>#<delegation>`` —
  never as the person.
* **Grade B** — a person at a terminal typed yes (``user_terminal``), or
  a person at a terminal opened a standing window (``standing_window``,
  see :mod:`kiln.consent_windows`) or turned on always allow for one
  printer (``always_allow``, the same record with no end).  A terminal
  is a fact about the process, not about a person, so on the hosted
  multi-tenant server grade B is not accepted.

A yes is for ONE print, on the printer it was aimed at.  A person may
name a wider scope — a list of printers, or the fleet — and ``matches()``
honors it; the default is the one printer.  A yes never becomes a
window: a window is a separate record a person opens on purpose.

The dialog can carry that purpose.  Its main field is a choice — this
print only, this print and the next two hours, this print and the rest
of today, or no — beside a length the person may type and, on the fleet
tier, this printer or every printer.  The choice is the person's,
because it comes back through the host's elicitation channel, which the
agent does not hold: the server sends an ``elicitation/create`` request
to the CLIENT, and only the client's JSON-RPC response answers it.  A
"for a while" answer opens a standing window through
:func:`kiln.consent_windows.open_window_from_dialog`, the second of the
doors a window can be opened through (the first is a terminal; on the
hosted server the account's own store, which kiln-pro's delegation
record backs).  A person who never opens a terminal gets the window
feature this way; nothing here gives an agent a way to open one.

Identity is recorded as what it is: ``os_user:<name>`` locally; on the
hosted server the hook's account (``account:<id>#<approval>``), or the
agent that said go and whose yes it rested on (``agent:<id> under
account:<id>#<record>``); and nothing where nothing is known.
"""

from __future__ import annotations

import logging
import os
import re
import time
import unicodedata
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from kiln.cli_command import kiln_command

logger = logging.getLogger(__name__)

#: How the approval was obtained, recorded on every print it authorizes so
#: the audit trail says which rung of the ladder was actually used.
SOURCE_ELICITED = "user_elicited"
SOURCE_PREVIEW_TOKEN = "preview_token"
SOURCE_STANDING_OPT_IN = "standing_opt_in"
SOURCE_CI_BYPASS = "ci_bypass"
#: A person at a terminal was shown the preview (or, when nothing could be
#: rendered, the description of the job) and typed yes.
SOURCE_TERMINAL = "user_terminal"
#: A plate built from an approved input — copies of one approved mesh, one
#: object cut out of an approved plate — starts under the input's approval.
SOURCE_DERIVED = "derived"
#: A person at a terminal opened a standing window covering this printer.
SOURCE_WINDOW = "standing_window"
#: A person at a terminal turned on always allow for this printer: a
#: standing window with no end, for one machine
#: (:func:`kiln.consent_windows.open_always`).  Its own word, so every
#: start that rests on it reads apart from one inside a timed window.
SOURCE_ALWAYS = "always_allow"
#: A person typed the code Kiln showed on this machine's screen
#: (:mod:`kiln.screen_code`): the agent relayed the words, the code proved
#: someone at the screen chose to type them.  The terminal's rung.
SOURCE_CODE = "user_code"
#: The hosted server's account approved this file (the hook below).
SOURCE_HOSTED_APPROVAL = "hosted_account_approval"
#: An agent started this under a delegation the hosted server's account
#: granted it — the account's yes, for a while, to a named agent, on
#: named printers (the same hook answers; kiln-pro keeps the record).
SOURCE_HOSTED_DELEGATION = "hosted_delegation"
#: What the hook may answer with.  Anything else it returns is not a yes.
HOSTED_SOURCES = (SOURCE_HOSTED_APPROVAL, SOURCE_HOSTED_DELEGATION)
#: The account's word for prints a person allowed on this computer until a set time.
PERMISSION_WINDOW = "machine_window"

GRADE_A = "A"
GRADE_B = "B"

#: A consent that covers every printer.
SCOPE_FLEET = "fleet"
#: A consent that covers any file (a window is about printers, not files).
ANY_FILE = "*"

#: How many copies of the part one plate of a print may hold, the fewest and
#: the most: ``(2, 2)`` for 2 copies, ``(1, 6)`` for as many of 6 as fit.
Copies = tuple[int, int]
#: One of the part: every print whose question said no number.
ONE_COPY: Copies = (1, 1)


def grade_of(source: str) -> str | None:
    """``"A"`` when the host or the account held the pen, ``"B"`` when a
    terminal did, ``None`` for a source that is not a person's yes of its
    own (a derived plate rides its input's; a bypass is not a yes)."""
    if source in (SOURCE_ELICITED, *HOSTED_SOURCES):
        return GRADE_A
    if source in (SOURCE_TERMINAL, SOURCE_WINDOW, SOURCE_ALWAYS, SOURCE_CODE):
        return GRADE_B
    return None


# ---------------------------------------------------------------------------
# The dialog — what a person can say yes to, on every surface
# ---------------------------------------------------------------------------
#
# One form and one parser, used by every surface that can put a question to
# a person: the MCP host's dialog (``kiln.mcp_compat.ask_user_to_confirm``),
# the hosted server's stateless "input required, call again with the
# answer" shape, and a native app's own sheet over the REST door.  Each
# surface draws it its own way; none of them gets its own vocabulary, so
# the person is asked the same question everywhere and the answer means
# the same thing everywhere.

#: The main field: three yeses and a no.  The two "for a while" yeses open
#: a standing window; a typed length (below) is a yes for that long.
CHOICE_THIS_PRINT = "this_print"
CHOICE_NEXT_TWO_HOURS = "next_two_hours"
CHOICE_REST_OF_TODAY = "rest_of_today"
CHOICE_NO = "no"

#: ``(value, the words the person sees)`` in the order the dialog shows
#: them.  Both halves are user-visible: hosts render ``enumNames``.
DIALOG_CHOICES: tuple[tuple[str, str], ...] = (
    (CHOICE_THIS_PRINT, "Yes, this print only"),
    (CHOICE_NEXT_TWO_HOURS, "Yes, and for the next 2 hours without asking again"),
    (CHOICE_REST_OF_TODAY, "Yes, and for the rest of today without asking again"),
    (CHOICE_NO, "No"),
)

#: The two choices offered where a window cannot be honored (the hosted
#: server with no window store).  Offering a window that will not open is
#: a dialog that lies.
DIALOG_CHOICES_NO_WINDOW: tuple[tuple[str, str], ...] = tuple(
    c for c in DIALOG_CHOICES if c[0] in (CHOICE_THIS_PRINT, CHOICE_NO)
)

#: Where a "for a while" answer applies.  "Every printer" is offered only
#: on an install whose tier runs several printers at once (the fleet
#: tier's, like running them is); the writer refuses it below that tier
#: whichever door it came through.
WHERE_THIS_PRINTER = "this_printer"
WHERE_EVERY_PRINTER = "every_printer"
WHERE_CHOICES: tuple[tuple[str, str], ...] = (
    (WHERE_THIS_PRINTER, "This printer only"),
    (WHERE_EVERY_PRINTER, "Every printer"),
)

#: The field names on the wire — what a native sheet or the hosted
#: "input required" shape has to fill.  Pinned by a test so a renderer
#: written against them does not drift.
FIELD_ANSWER = "answer"
FIELD_FOR_HOW_LONG = "for_how_long"
FIELD_WHERE = "where"

#: The longest a standing window lasts, through EVERY door that takes a
#: length.  Longer than a day is not a longer window: it is always allow,
#: which has no length, covers one printer, and is turned on only at a
#: terminal (:func:`kiln.consent_windows.open_always`) — or one of the
#: two auto-print switches, which cover their own flows.
MAX_WINDOW_SECONDS = 24 * 3600.0

_TWO_HOURS = 2 * 3600.0
#: A "rest of today" answered in the last minute of the day still opens
#: for a minute: a window that has run out before the gate reads it is
#: an answer thrown away.
_SHORTEST_WINDOW = 60.0


def parse_duration(text: str) -> float:
    """``2h``, ``30m``, ``90s``, ``1d`` → seconds.  A bare number is hours.
    Raises ``ValueError`` in plain words for anything it cannot read."""
    raw = str(text or "").strip().lower()
    if not raw:
        raise ValueError("a duration is needed, like 2h or 30m")
    units = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}
    unit = 3600.0
    if raw[-1] in units:
        unit = units[raw[-1]]
        raw = raw[:-1]
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"could not read {text!r} as a duration, like 2h or 30m") from exc
    seconds = value * unit
    if seconds <= 0:
        raise ValueError("a window has to last longer than nothing")
    return seconds


def check_window_length(seconds: float) -> float:
    """The one cap, for both doors: raises ``ValueError`` past
    :data:`MAX_WINDOW_SECONDS` or at zero; returns *seconds* otherwise."""
    if not isinstance(seconds, (int, float)) or seconds <= 0:
        raise ValueError("a window has to last longer than nothing")
    if seconds > MAX_WINDOW_SECONDS:
        raise ValueError(
            f"a standing window lasts at most 24 hours ({seconds / 3600:.0f}h was asked for); "
            "open another when it runs out"
        )
    return float(seconds)


def seconds_until_local_midnight(now: float | None = None) -> float:
    """From *now* to the next local midnight, DST-aware, never under a minute."""
    now = time.time() if now is None else now
    t = time.localtime(now)
    midnight = time.mktime((t.tm_year, t.tm_mon, t.tm_mday + 1, 0, 0, 0, 0, 0, -1))
    return max(_SHORTEST_WINDOW, midnight - now)


def window_seconds_for(choice: str, now: float | None = None, typed: str = "") -> float:
    """How long a window the answer opens; ``0`` for an answer that opens
    none.  A typed length wins over the choice — it is the more specific
    thing the person said.  Raises ``ValueError`` for a typed length that
    cannot be read or is past the cap; the caller decides what that costs
    (the print itself, never: the yes to it stands)."""
    if str(typed or "").strip():
        return check_window_length(parse_duration(typed))
    if choice == CHOICE_NEXT_TWO_HOURS:
        return _TWO_HOURS
    if choice == CHOICE_REST_OF_TODAY:
        return seconds_until_local_midnight(now)
    return 0.0


@dataclass(frozen=True)
class DialogAnswer:
    """What the person's dialog came back with, whichever surface drew it.

    Built in exactly one place — :func:`answer_from_content`, from the
    content a host (or the hosted wire, or a native sheet) handed back —
    and consumed by :func:`consent_from_dialog_answer` in ``kiln.server``.
    ``action`` is ``accept``, ``decline``, ``cancel`` or ``unavailable``
    (the question could not be put, or the answer was not on the form;
    never a yes).  On an accept, ``choice`` is the option picked,
    ``typed_duration`` the length typed (raw, possibly unreadable), and
    ``where`` this printer or every printer.
    """

    action: str
    detail: str = ""
    choice: str = ""
    typed_duration: str = ""
    where: str = ""

    @property
    def accepted(self) -> bool:
        return self.action == "accept"

    @property
    def opens_window(self) -> bool:
        """True for a yes that also asks for a standing window — a "for a
        while" choice, or any typed length (readable or not: an unreadable
        one is reported, not silently dropped)."""
        if not self.accepted:
            return False
        return bool(self.typed_duration.strip()) or window_seconds_for(self.choice) > 0

    @property
    def wants_every_printer(self) -> bool:
        return self.where == WHERE_EVERY_PRINTER

    def describe_window_ask(self) -> str:
        """The window the person asked for, in their words, for a report."""
        if self.typed_duration.strip():
            length = self.typed_duration.strip()
        else:
            length = {CHOICE_NEXT_TWO_HOURS: "the next 2 hours", CHOICE_REST_OF_TODAY: "the rest of today"}.get(
                self.choice, self.choice,
            )
        where = "every printer" if self.wants_every_printer else "this printer"
        return f"{length} on {where}"


def dialog_form(*, offer_window: bool = True, offer_fleet: bool = False):
    """The form, as a pydantic model: the one shape every surface renders.

    Everything about it is user-visible — hosts render the class name as
    the dialog title, the docstring as its description, the field
    descriptions as help — so nothing in it explains the implementation.
    The choice fields are strings with ``enum``/``enumNames``: the one
    enum shape form-mode elicitation allows on both SDK majors (``Literal``
    and ``Enum`` fields are refused by the 1.x validator).  Every field has
    a default, so none is required and a reflexive accept starts nothing.
    """
    from pydantic import BaseModel, Field

    choices = DIALOG_CHOICES if offer_window else DIALOG_CHOICES_NO_WINDOW
    fields: dict[str, Any] = {
        FIELD_ANSWER: (
            str,
            Field(
                default=CHOICE_NO,
                description=(
                    "Yes starts this print. A 'for a while' answer also lets prints "
                    "start without asking you each time; you can close that early at any time."
                    if offer_window
                    else "Yes starts this print. No leaves the printer idle."
                ),
                json_schema_extra={
                    "enum": [v for v, _ in choices], "enumNames": [label for _, label in choices],
                },
            ),
        ),
    }
    if offer_window:
        fields[FIELD_FOR_HOW_LONG] = (
            str,
            Field(
                default="",
                description=(
                    "Or type how long, like 45m, 3h or 1d (24 hours at most). "
                    "A typed length wins over the choice above; blank keeps the choice."
                ),
            ),
        )
    if offer_window and offer_fleet:
        fields[FIELD_WHERE] = (
            str,
            Field(
                default=WHERE_THIS_PRINTER,
                description="Where a 'for a while' answer applies.",
                json_schema_extra={
                    "enum": [v for v, _ in WHERE_CHOICES], "enumNames": [label for _, label in WHERE_CHOICES],
                },
            ),
        )

    from pydantic import create_model

    model = create_model("StartThisPrint", __base__=BaseModel, **fields)
    model.__doc__ = "Confirm before the printer starts."
    return model


def dialog_schema(*, offer_window: bool = True, offer_fleet: bool = False) -> dict[str, Any]:
    """The same form as plain JSON schema, for a surface that speaks the
    wire directly (the hosted "input required" shape, a REST door)."""
    return dialog_form(offer_window=offer_window, offer_fleet=offer_fleet).model_json_schema()


# ---------------------------------------------------------------------------
# The same question over a door with no dialog channel (REST)
# ---------------------------------------------------------------------------
#
# A native app and the hosted "call again with the answer" wire have no
# elicitation channel; the tool's answer has to CARRY the question.  This is
# the envelope both use, defined here so the desktop sheet, the hosted route
# and the MCP dialog cannot drift apart.  The contract, in full:
#
# * A refused tool result carries ``input_required`` (below) beside an
#   ``error`` whose code is ``CONSENT_REQUIRED``.  Its ``schema`` is exactly
#   :func:`dialog_schema`; the properties present ARE the fields to show
#   (absent means not offered), each with a ``default``; nothing is
#   required, so a reflexive accept starts nothing.  ``message`` is shown
#   to the person verbatim.  ``request_id`` is present only when the
#   server seals its asks (the hosted server), and then the answer names it.
# * The person's filled form comes back on the SAME call made again, with
#   the same arguments, as JSON in the ``X-Kiln-Input-Responses`` header:
#   ``{"action": "accept", "content": {<field>: <value>, ...}}``, or
#   ``{"action": "decline"}`` / ``{"action": "cancel"}``, plus
#   ``"request_id"`` when one was given.  A header, not an argument, so
#   nothing a model can put in ``arguments`` is ever read as an answer —
#   and a client strips any answer-shaped key it finds there.
# * A server honors the header only from a person's own session — a
#   browser, or an app signed in as them on their own machine — never from an agent
#   session or a bare key; an agent's header is refused, and the refusal
#   says so.

#: The key on a refused tool result that carries the question to put.
INPUT_REQUIRED_KEY = "input_required"
#: The error code beside it.
CODE_CONSENT_REQUIRED = "CONSENT_REQUIRED"
#: The header the re-call carries the filled form in, as JSON.
INPUT_RESPONSES_HEADER = "X-Kiln-Input-Responses"
#: What the envelope is about, so a renderer can pick the right sheet.
INPUT_KIND_PRINT_CONSENT = "print_consent"


def input_required_block(
    *, message: str, offer_window: bool = True, offer_fleet: bool = False, request_id: str = "",
) -> dict[str, Any]:
    """The question, ready to ride a refused tool result over REST: data
    only — the rules are the contract above, not prose on the wire.
    ``schema`` is exactly :func:`dialog_schema` for the offer; *request_id*
    rides only when a surface that seals its asks gave one."""
    block: dict[str, Any] = {
        "kind": INPUT_KIND_PRINT_CONSENT,
        "message": message,
        "schema": dialog_schema(offer_window=offer_window, offer_fleet=offer_fleet),
    }
    if request_id:
        block["request_id"] = request_id
    return block


def _field(content: Any, name: str) -> Any:
    if isinstance(content, dict):
        return content.get(name)
    return getattr(content, name, None)


def answer_from_content(
    action: str, content: Any, *, offer_window: bool = True, offer_fleet: bool = False,
) -> DialogAnswer:
    """The one parser: what the person's response means.

    *action* is the envelope (``accept`` / ``decline`` / ``cancel``);
    *content* the filled form, as an object or a dict.  An "accept"
    carrying "no" is a decline, whatever the envelope calls it.  An
    answer that was not on the form — a value the person could not have
    picked, or a field the form did not show — is ``unavailable``: a host
    that hands back something the person could not have said has not
    asked them.  That is also the one gap through which a wider or longer
    window could have been requested, and it is closed here, once, for
    every surface.
    """
    action = str(action or "").lower()
    if action in ("decline", "cancel"):
        return DialogAnswer(action, "")
    if action != "accept":
        return DialogAnswer("unavailable", f"unexpected_action:{action or 'none'}")
    choices = DIALOG_CHOICES if offer_window else DIALOG_CHOICES_NO_WINDOW
    offered = [v for v, _ in choices]
    answer = str(_field(content, FIELD_ANSWER) or "").strip()
    if answer == CHOICE_NO:
        return DialogAnswer("decline", "answered_no")
    if answer not in offered:
        return DialogAnswer("unavailable", f"unexpected_choice:{answer or 'none'}")
    typed = str(_field(content, FIELD_FOR_HOW_LONG) or "").strip() if offer_window else ""
    if not offer_window and str(_field(content, FIELD_FOR_HOW_LONG) or "").strip():
        return DialogAnswer("unavailable", "unexpected_field:for_how_long")
    where = str(_field(content, FIELD_WHERE) or "").strip() or WHERE_THIS_PRINTER
    if where not in (v for v, _ in WHERE_CHOICES) or (where == WHERE_EVERY_PRINTER and not offer_fleet):
        return DialogAnswer("unavailable", f"unexpected_where:{where}")
    return DialogAnswer("accept", "", choice=answer, typed_duration=typed, where=where)


def _norm(value: str | None) -> str:
    """File names and printer names compare case- and path-insensitively.

    A tool may be handed ``/tmp/Benchy.3MF`` and hand the printer back
    ``benchy.3mf``; those are the same print, and a consent that refused
    the second would train users to approve twice.
    """
    if not value:
        return ""
    text = str(value).strip().replace("\\", "/")
    return (text.rsplit("/", 1)[-1] or text).lower()


@dataclass(frozen=True)
class PrintConsent:
    """One person's yes, to one print, on the machine(s) they named."""

    tool: str
    file_name: str
    printer_name: str | None
    granted_at: float = field(default_factory=time.time)
    source: str = SOURCE_ELICITED
    #: ``None`` — the one printer the print is aimed at (``printer_name``);
    #: a tuple of names; or :data:`SCOPE_FLEET`.  A person names anything
    #: wider than the default.
    scope: tuple[str, ...] | str | None = None
    #: A yes with an end.  Only a window has one; a plain yes lives as
    #: long as its call and no longer.
    expires_at: float | None = None
    #: Who said it, labelled: ``os_user:adam``, ``account:acct_…``, or
    #: ``""`` when nothing is known.  Never guessed.
    identity: str = ""
    #: The door the person looked through, when the door that took the
    #: yes also judged the preview (the terminal path: ``url``/``png``
    #: from the token judge, or ``described`` when nothing could be
    #: drawn and the person was told so).  Empty for a dialog or a
    #: window, which cannot show anything; those need a token.
    door: str = ""
    #: The standing window this yes rests on, for the audit line.
    window_id: str = ""
    #: The kind of standing permission the account says this yes is
    #: (:data:`PERMISSION_WINDOW` for one with an end), or ``""`` when it says none.
    permission: str = ""
    #: Read from the record Kiln's servers sent with a relayed start
    #: (:mod:`kiln.bridge_client`, the one place that sets it).
    relayed: bool = False
    #: The servers it came through put a question about a sliced plate on the
    #: person's phone (:mod:`kiln.plate_yes`).
    plate_asks: bool = False
    #: The person, approving this one print, also chose to print it without
    #: the bed-size check, because Kiln knows no bed for the printer.  Only a
    #: person's own approval of one print can carry it (the web's print page,
    #: through the relay: ``kiln.bridge_client``); never a window, a
    #: delegation or an agent's word, and it lives as long as the call.
    unchecked_bed: bool = False
    #: The sha256 of the bytes this yes was asked about (the file the
    #: dialog, the screen's code or the account's card described), or
    #: ``""`` when the yes named no bytes (a window).  The start is checked
    #: against it (:mod:`kiln.approved_bytes`).
    file_sha256: str = ""
    #: The sha256 of the print file whose picture the door that took this yes
    #: showed, when Kiln itself made that picture and knows it is the one
    #: shown; ``""`` otherwise, and a preview token then has to prove it.
    preview_sha256: str = ""
    #: The id of the record Kiln's servers made for the start this yes
    #: covers (:func:`as_start_event_id`), or ``""`` when they made none.
    #: The print's own row takes it at the start, so its ending can name
    #: the start it ends.
    start_event_id: str = ""
    #: The name of this one yes to one print
    #: (:func:`kiln.print_signoff.new_approval_id`): it starts one print and
    #: no more.  ``""`` for a yes that covers more than one (a window, a run).
    approval_id: str = ""
    tool_slot_approval: dict[str, Any] | None = None
    #: The spool the question named (:func:`kiln.spool_pick.picked`), or ``None``.
    spool: dict[str, Any] | None = None
    #: How many copies of the part the question said: a start of any other
    #: number is a print they were not asked about.
    copies: Copies = ONE_COPY

    def scope_covers(self, printer_name: str | None) -> bool:
        if self.scope is None:
            # The default: the printer the print was aimed at.  A question
            # that never named a machine cannot vouch for a particular
            # one, so it is consent to the file wherever the tool was
            # already aimed, rather than silently authorizing a second
            # printer.
            return not (self.printer_name and _norm(printer_name) != _norm(self.printer_name))
        if self.scope == SCOPE_FLEET:
            return True
        return _norm(printer_name) in {_norm(s) for s in self.scope}

    def matches(self, *, file_name: str, printer_name: str | None) -> bool:
        """True when this consent covers the print now being started."""
        if self.expires_at is not None and time.time() >= self.expires_at:
            return False
        if self.file_name != ANY_FILE and _norm(file_name) != _norm(self.file_name):
            return False
        return self.scope_covers(printer_name)

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool": self.tool,
            "file_name": self.file_name,
            "printer_name": self.printer_name,
            "granted_at": self.granted_at,
            "source": self.source,
            "scope": list(self.scope) if isinstance(self.scope, tuple) else self.scope,
            "expires_at": self.expires_at,
            "identity": self.identity,
            "door": self.door,
            "window_id": self.window_id,
            "unchecked_bed": self.unchecked_bed,
            "file_sha256": self.file_sha256,
        }


# ---------------------------------------------------------------------------
# The hosted account approval — a hook, not an implementation
# ---------------------------------------------------------------------------

#: ``hook(*, file_name, file_hash, printer_name) -> PrintConsent | None``.
#: The hosted server registers one that asks its own store whether the
#: signed-in account approved these bytes — or, when the caller is an
#: agent, whether that account delegated this printer to it for a while
#: (``source`` names which: :data:`HOSTED_SOURCES`); public Kiln ships
#: none.  The hook resolves the calling principal itself from the request
#: it is serving — the gate does not know accounts or agents, and must not
#: guess either.
_hosted_hook = None


def register_hosted_approval_hook(hook) -> None:
    """Install (or, with ``None``, remove) the hosted account-approval hook."""
    global _hosted_hook  # noqa: PLW0603
    _hosted_hook = hook


# ---------------------------------------------------------------------------
# What the file IS — a hook, not an implementation
# ---------------------------------------------------------------------------

#: ``hook(*, file_name, local_path) -> str | None``: one line about the
#: file the person is approving, in the words of the record it was made
#: from — what was drawn, how thick, whether a CAD export is exact.  The
#: dialog describes a job it cannot show; this is the one line that can say
#: what the job IS rather than what it is called.  Public Kiln ships no
#: implementation: the design record and its words live with the served
#: side (kiln-pro), and the dialog only shows the line it is handed.
#: ``file_name`` is the tool's file argument as given (a printer-side name
#: or a local path); ``local_path`` is a readable copy when one is known.
_description_hook = None


def register_print_description_hook(hook) -> None:
    """Install (or, with ``None``, remove) the hook that describes the file."""
    global _description_hook  # noqa: PLW0603
    _description_hook = hook


def print_description_hook():
    return _description_hook


def describe_file_for_approval(*, file_name: str, local_path: str | None = None) -> str | None:
    """The served side's one line about the file, or ``None``.

    One line, always: a hook that hands back several is folded onto one,
    because the dialog's ``extra`` rows are single lines.  A hook that
    raises, or answers with anything but text, contributes nothing — a
    dialog that fails to open would be worse than one with a row missing.
    """
    hook = _description_hook
    if hook is None:
        return None
    try:
        line = hook(file_name=file_name, local_path=local_path)
    except Exception:  # noqa: BLE001 — the dialog must still open
        logger.debug("print description hook failed for %s", file_name, exc_info=True)
        return None
    if not isinstance(line, str):
        return None
    line = " ".join(line.split())
    return line or None


def hosted_approval_hook():
    return _hosted_hook


def _ask_hosted_hook(*, file_name: str, printer_name: str | None) -> PrintConsent | None:
    hook = _hosted_hook
    if hook is None:
        return None
    try:
        file_hash = None
        try:
            from kiln.preview_gate import hash_file

            digest = hash_file(str(file_name))
            file_hash = None if digest.startswith("NO_FILE:") else digest
        except Exception:  # noqa: BLE001
            file_hash = None
        answer = hook(file_name=file_name, file_hash=file_hash, printer_name=printer_name)
    except Exception:  # noqa: BLE001 — a hook that fails has not said yes
        return None
    if not isinstance(answer, PrintConsent) or answer.source not in HOSTED_SOURCES:
        return None
    return answer


#: Consent for the tool call currently being served.  Two writers — the
#: tool-call wrapper in ``kiln.server`` (a person's yes) and
#: ``_covered_by_approval`` there (a plate derived from an approved input)
#: — and one reader (the preview gate); anything else reading this would be
#: a second opinion on a question that has one answer.  The bed check reads
#: one more fact off it (:func:`person_chose_unchecked_bed`), a different
#: question the same yes may answer.
_current: ContextVar[PrintConsent | None] = ContextVar(
    "kiln_current_print_consent", default=None,
)


def set_consent(consent: PrintConsent | None):
    """Record the answer for this call.  Returns a token to reset with."""
    return _current.set(consent)


def current_consent() -> PrintConsent | None:
    """The yes recorded for the call being served, whatever print it is for."""
    return _current.get()


_START_EVENT_ID = re.compile(r"evt_[0-9a-f]{16}")


def as_start_event_id(value: Any) -> str:
    """*value* when it is the id of a start record on Kiln's servers
    (``evt_`` and sixteen lowercase hex digits), else ``""``.  The one test
    of that shape: an id that fails it is dropped wherever it arrived."""
    return value if isinstance(value, str) and _START_EVENT_ID.fullmatch(value) else ""


def start_event_of_this_call() -> str:
    """The start record this call's yes carries, or ``""``: no yes, a yes
    past its end, or a yes Kiln's servers recorded no start for."""
    consent = _current.get()
    if consent is None:
        return ""
    if consent.expires_at is not None and time.time() >= consent.expires_at:
        return ""
    return as_start_event_id(consent.start_event_id)


def person_chose_unchecked_bed(printer_name: str | None) -> bool:
    """Whether this call's yes, on the printer being started, is a person's
    choice to print without the bed-size check (:attr:`PrintConsent.unchecked_bed`).
    Read by the print-start gate for a printer whose bed Kiln does not know;
    ``False`` whenever nobody chose it, so the start waits as before."""
    consent = _current.get()
    if consent is None or not consent.unchecked_bed:
        return False
    if consent.expires_at is not None and time.time() >= consent.expires_at:
        return False
    return consent.scope_covers(printer_name)


#: Why nobody was asked on this call, when nobody was: ``host_cannot_ask``
#: (the host declared no elicitation) or ``unavailable:<detail>`` (it
#: declared it and the question still could not be put).  Read by the
#: gate's refusal so it can say, plainly, that no dialog is coming and
#: the person's yes has to come from a terminal.  Never a yes.
NOT_ASKED_HOST_CANNOT = "host_cannot_ask"
#: A code was shown on this machine's screen instead; the refusal says so
#: and names the tool the agent relays the person's words through.  May
#: carry ``:hook=<path>`` when the host's dialog was skipped because its
#: own hooks answer dialogs.
NOT_ASKED_CODE_SHOWN = "code_shown"
#: A code could not be shown just now (too many guesses, too many codes);
#: carries ``:<seconds>`` to wait.
NOT_ASKED_CODE_COOLDOWN = "code_cooldown"
#: Appended, last, to any reason above when the signed-in account is
#: holding an ask about this print (``:pending=<id>``), so the refusal can
#: name the page where a person answers it.
NOT_ASKED_PENDING_TAG = ":pending="

_not_asked: ContextVar[str] = ContextVar("kiln_print_consent_not_asked", default="")


def note_not_asked(reason: str):
    """Record that this call asked nobody, and why.  Returns a token to
    reset with — :func:`reset_consent` takes it like a consent token."""
    return _not_asked.set(str(reason or ""))


def why_not_asked() -> str:
    """The reason recorded for this call, or ``""`` when a question was put
    (or nothing recorded one)."""
    return _not_asked.get()


#: How many of the person's devices were alerted about the ask this call
#: put to the account, as the server said: ``None`` when no ask is held or
#: the server did not say.  Read by the refusal, which says an alert went
#: out only when one did.
_alerted_devices: ContextVar[int | None] = ContextVar("kiln_print_consent_alerted_devices", default=None)


def note_alerted_devices(count: int | None) -> None:
    _alerted_devices.set(count if isinstance(count, int) and not isinstance(count, bool) else None)


def alerted_devices() -> int | None:
    """The count recorded for this call, or ``None`` (unknown)."""
    return _alerted_devices.get()


def reset_consent(token) -> None:
    """Drop the answer — or the not-asked note — when its call ends.
    Always in a ``finally``.  A token knows its own variable, so the one
    reset serves both records the wrapper keeps."""
    with _suppress():
        token.var.reset(token)


#: What became of the window a dialog answer asked for, when it did NOT
#: open: ``{"opened": False, "asked_for": "...", "reason": "..."}``.  Set
#: by the grant, read once by the line every print result carries, so the
#: person is told in the moment rather than finding out when the next
#: print asks again.  Not reset by the wrapper: the result hook runs after
#: the wrapper's cleanup, in the same context, and takes it.  Cleared at
#: the start of every consent call, so nothing stale rides a later result.
_window_outcome: ContextVar[dict[str, Any] | None] = ContextVar(
    "kiln_print_consent_window_outcome", default=None,
)


def note_window_outcome(outcome: dict[str, Any] | None) -> None:
    _window_outcome.set(dict(outcome) if outcome else None)


def take_window_outcome() -> dict[str, Any] | None:
    """The outcome recorded for this call, consumed."""
    outcome = _window_outcome.get()
    if outcome is not None:
        _window_outcome.set(None)
    return outcome


#: The look at the plate taken for the call being served, when its start
#: rests on always allow: ``(printer, taken_at_monotonic, look)``.  One
#: look per call -- the asker takes it, the gate and the line on the
#: result read it -- because each look fetches a frame from the camera.
#: Honored only briefly, so a look can never be read by a later call.
_unasked_look: ContextVar[tuple[str, float, Any] | None] = ContextVar(
    "kiln_print_consent_unasked_look", default=None,
)
_UNASKED_LOOK_READ_WITHIN_S = 30.0


def note_unasked_look(printer_name: str | None, look: Any) -> None:
    """Record the look taken for this call; ``look=None`` forgets it."""
    _unasked_look.set(None if look is None else (_norm(printer_name), time.monotonic(), look))


def unasked_look_noted(printer_name: str | None) -> Any | None:
    """The look noted for this call and this printer, or ``None``."""
    noted = _unasked_look.get()
    if noted is None or noted[0] != _norm(printer_name):
        return None
    if time.monotonic() - noted[1] > _UNASKED_LOOK_READ_WITHIN_S:
        return None
    return noted[2]


#: The look at the plate taken before a person is asked about this call's
#: print, and the answer that holds the start when it cannot go on yet:
#: ``(printer, look, held)``.  Set by the asker; the gate returns *held*, and
#: the result says what the look was.
_asked_look: ContextVar[tuple[str, Any, dict[str, Any] | None] | None] = ContextVar(
    "kiln_print_consent_asked_look", default=None,
)


def note_asked_look(printer_name: str | None, look: Any, *, held: dict[str, Any] | None = None) -> None:
    """Record the look taken before this call's print is asked about, and
    *held*, the answer to give instead of asking; ``look=None`` with no
    *held* forgets both."""
    _asked_look.set(None if look is None and held is None else (_norm(printer_name), look, held))


def asked_look_noted(printer_name: str | None) -> Any | None:
    """The look noted before this call's print was asked about, or ``None``."""
    noted = _asked_look.get()
    return noted[1] if noted is not None and noted[0] == _norm(printer_name) else None


def held_this_call() -> dict[str, Any] | None:
    """The answer that holds the print of the call being served, whichever
    printer it is aimed at, or ``None``."""
    noted = _asked_look.get()
    return noted[2] if noted is not None else None


def held_before_asking(printer_name: str | None) -> dict[str, Any] | None:
    """The answer that holds this call's print before anybody is asked, or ``None``."""
    noted = _asked_look.get()
    return noted[2] if noted is not None and noted[0] == _norm(printer_name) else None


def unasked_look(printer_name: str | None) -> Any:
    """The look at *printer_name*'s plate for this call: the one already
    noted, else taken now and noted."""
    noted = unasked_look_noted(printer_name)
    if noted is not None:
        return noted
    from kiln import consent_windows

    look = consent_windows.look_at_bed(printer_name)
    note_unasked_look(printer_name, look)
    return look


def consent_for(
    *, file_name: str, printer_name: str | None, aimed_at: str | None = None,
) -> PrintConsent | None:
    """The live consent covering this print, or ``None``.

    Three places a yes can be, asked in order: the answer recorded for
    this call (a dialog, a terminal, a derived plate); the hosted
    account-approval hook; a standing window a person opened at a
    terminal.  ``None`` is the honest answer for "nobody said go" and for
    "somebody said go to a different print" alike.

    *aimed_at* is the printer an unnamed call resolves to.  A window, and
    the consent recorded for the call, are both matched on the printer the
    start is aimed at: a yes that names its printers covers an unnamed
    start only when it names the one that start goes to.
    """
    consent = _current.get()
    if consent is not None:
        # A yes was given for THIS call.  If it is about another print,
        # that is a mismatch to refuse, not a gap to fill from elsewhere.
        aimed = printer_name or aimed_at
        return consent if consent.matches(file_name=file_name, printer_name=aimed) else None
    hosted = _ask_hosted_hook(file_name=file_name, printer_name=printer_name)
    if hosted is not None:
        return hosted if hosted.matches(file_name=file_name, printer_name=printer_name) else None
    # On the hosted server the account's yes — an approval, or a standing
    # permission it granted the calling agent — is the hook's to answer,
    # and it just did or did not.  The window store there is read for
    # what is open (the status tool, the line on a result), never as a
    # second opinion on whether this print may start.
    with _suppress():
        from kiln.runtime_env import is_hosted_multitenant

        if is_hosted_multitenant():
            return None
    try:
        from kiln import consent_windows

        window = consent_windows.covering(aimed_at or printer_name, for_a_start=True)
    except Exception:  # noqa: BLE001 — an unreadable store is no window
        window = None
    if window is None:
        return None
    from kiln.plate_state import unvouched

    target = aimed_at or printer_name
    # Nobody is being asked, so under always allow the plate is looked at.
    # A look no eyes vouch for (a camera that gives nothing usable, a bed
    # seen holding more than the record names) is no yes from always allow
    # for this print; a window with an end may still cover it, below, and
    # with none the person is asked the ordinary way.  (A frame not yet
    # judged does not withdraw the yes -- the gate holds the start until
    # eyes have judged it.)
    if window.always and unvouched(unasked_look(target)):
        try:
            window = consent_windows.covering(target, for_a_start=True, timed_only=True)
        except Exception:  # noqa: BLE001 — an unreadable store is no window
            window = None
        if window is None:
            return None
    # A window with an end never rested on a look, except for a start
    # beside a part still on the plate: that bed is looked at first.
    if (
        not window.always
        and consent_windows.plate_holds_a_part(target)
        and unvouched(unasked_look(target))
    ):
        return None
    if window.always:
        # Always allow is for a machine, and ``covering`` has just matched
        # the machine this print is aimed at.  The consent is therefore
        # for the printer the call named, not for a list of names: the
        # entry's own name may be another label for the same machine.
        return PrintConsent(
            tool="kiln consent window --always",
            file_name=file_name,
            printer_name=printer_name,
            granted_at=window.set_at,
            source=SOURCE_ALWAYS,
            identity=window.set_by,
            window_id=window.id,
        )
    return PrintConsent(
        tool="kiln consent window",
        file_name=file_name,
        printer_name=printer_name,
        granted_at=window.set_at,
        source=SOURCE_WINDOW,
        scope=window.scope,
        expires_at=window.until,
        identity=window.set_by,
        window_id=window.id,
    )


#: The print-file suffixes a person never typed, dropped from the name they
#: read.  Longest first, so ``x.gcode.3mf`` loses both.
_PRINT_FILE_SUFFIXES = (".gcode.3mf", ".3mf", ".gcode", ".stl", ".obj", ".step", ".stp")

#: Characters that change how the text AROUND them is drawn without being
#: seen themselves — the bidirectional marks, embeddings, overrides and
#: isolates.  A file's name is chosen by whoever wrote the file, and one of
#: these can make a name read backwards on the very line a person approves.
_DIRECTION_CONTROLS = frozenset(
    "\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
)


#: What a part is called when nobody has named it and its file's name is
#: one a program made up.
UNNAMED_PART = "your part"

#: A name no person typed: a long run of letters and digits a program
#: numbered a file with.
_NUMBERED_BY_A_PROGRAM = re.compile(
    r"(?<![0-9a-z])(?=[0-9a-f]*[a-f])(?=[0-9a-f]*[0-9])[0-9a-f]{12,}(?![0-9a-z])", re.IGNORECASE,
)
#: What Kiln adds to a file's name when it writes a moved copy of it.
_KILN_COPY_TAILS = ("_bedcentered", "_placed")


def is_kiln_label(named: str) -> bool:
    """Whether *named* is plain words Kiln wrote for a part with no name of
    its own (so a door writes it into a sentence without quotes)."""
    return named == UNNAMED_PART or named.startswith("a part Kiln made")


def _named_by_a_program(stem: str) -> bool:
    return stem.lower().startswith("openscad-") or bool(_NUMBERED_BY_A_PROGRAM.search(stem))


def _when_words(path: str) -> str:
    try:
        made = time.localtime(os.path.getmtime(path))
        now = time.localtime()
        if (made.tm_year, made.tm_yday) == (now.tm_year, now.tm_yday):
            return " today"
        return time.strftime(" on %b %-d", made) if os.name != "nt" else ""
    except Exception:  # noqa: BLE001
        return ""


def _kiln_made_label(file_name: str) -> str:
    """What a file with a name a program made up is called: plain words
    Kiln writes itself, with when the very file being approved was made.
    Nothing here comes from what a caller said about the part: the question
    is the person's check on what is about to print, so it says only what
    Kiln can vouch for."""
    path = str(file_name or "").strip()
    try:
        if path and os.path.isfile(path):
            return f"a part Kiln made{_when_words(path)}"
    except Exception:  # noqa: BLE001
        pass
    return UNNAMED_PART


class SavedVersionName(str):
    """A saved design's name and version, as :func:`display_name` reads them
    from Kiln's own records of the bytes being approved: the name in quotes,
    because someone gave it, then the version number."""


def is_saved_version_name(named: str) -> bool:
    """Whether *named* is a saved design's name and version from Kiln's own
    records (a door writes it into a sentence as it is: its quotes are its own)."""
    return isinstance(named, SavedVersionName)


#: The most of a saved design's name an approval shows; its version number
#: is always shown whole after it.
_SAVED_NAME_CHARS = 40
#: The largest file read to find which saved version it is.
_NAME_BY_BYTES_MAX = 1024 * 1024 * 1024
_FULL_SHA256 = re.compile(r"^[0-9a-f]{64}$")
#: Marks that would open or close a quotation inside the quoted name.
_QUOTE_MARKS = frozenset("\"'`´“”„‟‘’‚‛«»‹›「」『』〝〞＂＇")
#: A stored name that reads as a sentence, an instruction to the person or
#: Kiln's own words is not shown as a name.
_NOT_A_NAME = re.compile(
    r"[?!]|\.\s|\.$|\bkiln\s+(?:says|said|made|makes|checked|checks|approved|approves|verified|vouches)\b"
    r"|\b(?:approve|approved|ignore)\b|\bsafe to (?:print|start|use)\b"
    r"|\b(?:say|press|tap|type|click)\s+(?:yes|go|ok|approve|allow)\b|\byour part\b|\bpart kiln made\b",
    re.IGNORECASE,
)


def saved_version_words(name: Any, number: Any = None) -> str:
    """``“KILN tag” v3``: a saved design's *name*, in quotes, and its version
    *number*, as every door shows them.  The name is put on one line;
    anything that cannot be seen and every quotation mark are dropped; a long
    name is cut on a word with an ellipsis; the number follows whole.  A
    *number* that is not a whole number from 1 is left out.  ``""`` for a
    name that is empty, one a program made up, or one that reads as a
    sentence, an instruction or Kiln's own words."""
    if not isinstance(name, str):
        return ""
    kept = "".join(
        " " if unicodedata.category(ch) == "Cc" else ch
        for ch in name
        if ch not in _DIRECTION_CONTROLS and ch not in _QUOTE_MARKS
    )
    shown = " ".join(kept.split())
    if not shown or _named_by_a_program(shown) or _NOT_A_NAME.search(shown):
        return ""
    if len(shown) > _SAVED_NAME_CHARS:
        cut = shown[: _SAVED_NAME_CHARS - 1].rstrip()
        head = cut.rpartition(" ")[0]
        shown = (head if len(head) >= _SAVED_NAME_CHARS // 2 else cut).rstrip(" ,.;:") + "…"
    if isinstance(number, int) and not isinstance(number, bool) and number >= 1:
        return f"“{shown}” v{number}"
    return f"“{shown}”"


def _sha256_of_file(path: str) -> str:
    import hashlib

    if os.path.getsize(path) > _NAME_BY_BYTES_MAX:
        return ""
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _saved_version_name(file_name: str, file_sha256: str = "") -> str:
    """The saved design's name and version the bytes being approved are, read
    from Kiln's own records of exactly those bytes; ``""`` when no record
    holds them as one design.

    The bytes are *file_sha256* (the content hash of the file the approval
    is bound to), else the file at *file_name* on this computer.  They are
    the model a saved version keeps, a copy Kiln made during this call that
    only moved or converted such a model, or a print file this computer
    sliced from one (:func:`kiln.print_lineage.models_of_sliced_file`),
    whether as sliced or with comment lines Kiln added for the printer's
    screen (:func:`kiln.monitor_twin.finished_from`).  One saved version
    names the design and its number; several versions of one design name
    the design alone (:func:`_words_on_record`).  Never raises."""
    try:
        from kiln.runtime_env import is_hosted_multitenant

        if is_hosted_multitenant():
            return ""
        from kiln import held_versions
        from kiln.monitor_twin import finished_from
        from kiln.print_lineage import models_of_sliced_file

        own = str(file_sha256 or "").strip().lower()
        own = own if _FULL_SHA256.match(own) else ""
        path = str(file_name or "").strip()
        part = ""
        if path and os.path.isfile(path):
            own = own or _sha256_of_file(path)
            from kiln.print_signoff import approved_part

            copied_from = approved_part(path)
            if copied_from and os.path.realpath(copied_from) != os.path.realpath(path) and os.path.isfile(copied_from):
                part = _sha256_of_file(copied_from)
        shas = [h for h in (own, part, *finished_from(own)) if h]
        for sha in list(shas):
            shas.extend(models_of_sliced_file(sha))
        # A copy that changed the saved part is not called by its name.
        found = held_versions.traced(shas, changed=False)
        return _words_on_record(found) if found.get("design_id") else ""
    except Exception:  # noqa: BLE001 -- records that cannot be read name nothing
        logger.debug("saved version not read for %s", file_name, exc_info=True)
        return ""


def _words_on_record(found: dict[str, Any]) -> str:
    """What Kiln's design history calls the version or design *found* names
    (``{"design_id", "version_id"?}``), with the version's number when
    *found* names one.  A design is called by the name its newest version
    holds (:func:`kiln.held_versions.newest_recipe`), else the
    version's own, else its id; a piece of a split of it, by the piece's
    own name first."""
    from kiln import held_versions
    from kiln.design_recipe import is_a_piece

    design_id = str(found["design_id"])
    held = held_versions.version(found["version_id"]) if found.get("version_id") else None
    own = held.recipe if held is not None else {}
    current = held_versions.newest_recipe(design_id) or {}
    number = own.get("version") if found.get("version_id") else None
    names = (own.get("name"), current.get("name")) if is_a_piece(own) else (current.get("name"), own.get("name"))
    for name in (*names, design_id):
        words = saved_version_words(name, number)
        if words:
            return SavedVersionName(words)
    return ""


def display_name(file_name: str, *, file_sha256: str = "") -> str:
    """How a person names a print file: ``consent_test_cube.gcode.3mf`` is
    ``consent test cube``.

    The file's own name, without the print-file suffix they never typed,
    underscores read as spaces, and whitespace — or anything that cannot be
    seen, which a notification or a toast would choke on — folded to single
    spaces and trimmed.  Never empty for a real name: one with nothing left
    is shown as its base name.

    The one rule for every consent door a PERSON reads: the approval
    dialog, the terminal's question, the code's banner, and the ask the
    account shows as a card.  A result written for the agent keeps the exact
    file name, because the agent has to hand that name back.

    Bytes Kiln's own records hold as a saved version are called by that
    version: ``KILN tag v3`` (a :class:`SavedVersionName`,
    :func:`_saved_version_name`).  *file_sha256* is the content hash of the
    file the approval is bound to, when the door already read it.

    A file name a program made up is never shown.  Such a part is called
    by a label Kiln writes itself from the file being approved
    (:func:`_kiln_made_label`: when it was made and its measured size), or
    :data:`UNNAMED_PART` when there is no file here to read.  Words a
    caller supplies about the part (a make's description, a start call's
    text, a design or version it names) are never shown as its name: the
    person is being asked to check what the caller is doing.
    """
    saved = _saved_version_name(file_name, file_sha256)
    if saved:
        return saved
    base = os.path.basename(str(file_name or "").strip())
    stem = base
    for suffix in _PRINT_FILE_SUFFIXES:
        if stem.lower().endswith(suffix) and len(stem) > len(suffix):
            stem = stem[: -len(suffix)]
            break
    for tail in _KILN_COPY_TAILS:
        if stem.lower().endswith(tail) and len(stem) > len(tail):
            stem = stem[: -len(tail)]
    if _named_by_a_program(stem):
        return _kiln_made_label(file_name)
    kept = "".join(
        " " if ch == "_" or unicodedata.category(ch) == "Cc" else ch
        for ch in stem
        if ch not in _DIRECTION_CONTROLS
    )
    return " ".join(kept.split()) or base


#: The rows an approval carries about the print itself
#: (:func:`what_the_print_is`), in the order they are shown, each with the
#: label every door shows it under.
PRINT_ROW_LABELS: dict[str, str] = {
    "print_anyway": "Print anyway",
    "experimental": "Experimental",
    "colours": "Colors",  # spelling-ok: wire key
    "check": "The part",
}
#: The row about the bed (:func:`kiln.plate_state.bed_row`), beside the ones
#: about the print itself.
BED_ROW = "bed"


def row_label(name: str) -> str:
    """The label the row *name* of :func:`what_the_print_is` is shown under."""
    return PRINT_ROW_LABELS.get(name) or str(name).replace("_", " ").strip().capitalize()


def print_rows_of(states: Any) -> dict[str, str]:
    """The rows an approval shows, said from *states*
    (:func:`what_the_print_states`) in the one wording of each, in the order
    of :data:`PRINT_ROW_LABELS`: ``print_anyway`` and ``experimental`` for
    the owner's words (:func:`kiln.experimental_print.word_rows`),
    ``colours`` (:func:`kiln.maker_slicer_notes.colors_row`) and ``check``  # spelling-ok: kept key
    for the printability verdict's sentence, word for word, when it asks
    for a check of the part.  Facts that do not check say nothing.  Never
    raises."""
    said: dict[str, str] = {}
    if not isinstance(states, dict):
        return said
    check = states.get("check")
    if isinstance(check, str) and check.strip():
        said["check"] = check.strip()
    try:
        from kiln import experimental_print

        said.update(experimental_print.word_rows(states.get("owner_words") or {}))
    except Exception:  # noqa: BLE001 -- the approval opens without the rows
        logger.debug("owner's word rows skipped", exc_info=True)
    try:
        from kiln.maker_slicer_notes import colors_row

        colors = colors_row(states["colours"]) if "colours" in states else None  # spelling-ok: wire key
        if colors:
            said["colours"] = colors  # spelling-ok: wire key
    except Exception:  # noqa: BLE001 -- the approval opens without the row
        logger.debug("colors row skipped", exc_info=True)
    return {name: said[name] for name in PRINT_ROW_LABELS if name in said}


def what_the_print_states(
    file_name: str, local_path: str | None, *, printer_id: str = "", material: str = "",
) -> dict[str, Any]:
    """The checked facts every door says a print's approval rows from:
    ``check`` (the printability verdict's sentence,
    :func:`kiln.plugins.validation_pipeline_tools.check_before_printing`)
    for a part the verdict asks a check of, judged for *printer_id* and
    *material* as the print door judges it, with ``part_check``, the same
    check as facts (``{"verdict": "check", "reasons": [...]}``,
    :func:`kiln.printability.check_reasons`) for a door that carries facts
    and never a sentence, ``owner_words``
    (``{word: facts}``, :func:`kiln.experimental_print.file_owner_words`)
    for a slice the owner said to print anyway and a print sliced for
    nozzles of different sizes, and ``colours``
    (:func:`kiln.maker_slicer_notes.colors_facts`) for a plate Kiln sliced
    in fewer colors than it holds.  Only what applies; *local_path* is the
    copy of the file on this computer, when there is one.  Never raises."""
    states: dict[str, Any] = {}
    try:
        from kiln.plugins.validation_pipeline_tools import check_before_printing

        found = check_before_printing(local_path or "", printer_id=printer_id, material=material)
        if found:
            states["check"], reasons = found
            states["part_check"] = {"verdict": "check", "reasons": reasons}
    except Exception:  # noqa: BLE001 -- the approval opens without the row
        logger.debug("the part's check skipped for %s", file_name, exc_info=True)
    try:
        from kiln import experimental_print

        words = experimental_print.file_owner_words(local_path)
        if words:
            states["owner_words"] = words
    except Exception:  # noqa: BLE001 -- the approval opens without the rows
        logger.debug("owner's word facts skipped for %s", file_name, exc_info=True)
    try:
        from kiln.maker_slicer_notes import colors_facts

        colors = colors_facts(file_name, local_path)
        if colors is not None:
            states["colours"] = colors  # spelling-ok: wire key
    except Exception:  # noqa: BLE001 -- the approval opens without the row
        logger.debug("colors facts skipped for %s", file_name, exc_info=True)
    return states


def what_the_print_is(
    file_name: str, local_path: str | None, *, printer_id: str = "", material: str = "",
) -> dict[str, str]:
    """The rows a person's approval carries about the print itself, the same
    at every door that asks, in the order of :data:`PRINT_ROW_LABELS`:
    ``print_anyway`` for a slice the owner said to print anyway,
    ``experimental`` for a print Kiln has not proven on a printer,
    ``colours`` for a plate Kiln sliced in fewer colors than it holds, and  # spelling-ok: kept key
    ``check`` for a part the printability verdict asks a check of, in the
    verdict's own words; each
    said from its checked facts (:func:`print_rows_of` of
    :func:`what_the_print_states`), the part judged for *printer_id* and
    *material* when the door knows them.  Only the rows that apply.  Never
    raises."""
    return print_rows_of(
        what_the_print_states(file_name, local_path, printer_id=printer_id, material=material)
    )


def several_of(named: str, copies: Copies = ONE_COPY) -> str:
    """The part *named*, with how many of it said first when it is more than
    one: ``2 copies of bracket``."""
    return f"{copies[1]} copies of {named}" if copies[1] > 1 else named


#: The row that says how a plate filled with copies prints
#: (:func:`copies_row`), beside the ones about the print itself.
COPIES_ROW = "copies"


def copies_row(copies: Copies, *, one_plate: bool = False) -> str | None:
    """What the person is told when as many copies as fit go on the plate and
    the rest wait, or ``None`` when all of them print at once.  *one_plate*
    is a door that prints this plate and queues nothing after it."""
    if copies[0] == copies[1]:
        return None
    if one_plate:
        return "as many as fit on the plate print now; Kiln says how many that is"
    return "as many as fit on the plate print now; the rest wait, and print once this plate is taken off and cleared"


def start_question(named: str, where: str = "", copies: Copies = ONE_COPY) -> str:
    """``Start printing “KILN tag” v3 on Bambu Lab A1?``: the question for the
    part *named* (:func:`display_name`) on the printer *where* names
    (`` on <printer>``, or ``""``).  A saved version's name (its quotes are
    its own) and Kiln's own words for a part are written as they are; a
    file's own name is quoted.  More than one of it is said first
    (:func:`several_of`)."""
    if not named:
        named = "this file"
    elif not (is_saved_version_name(named) or is_kiln_label(named)):
        named = f"“{named}”"
    return f"Start printing {several_of(named, copies)}{where}?"


@dataclass(frozen=True)
class SliceFacts:
    """Kiln's own facts about the print it is about to send, read from the
    print file and the printer: ``seconds`` and ``grams`` as the file's
    slicer states them, ``filaments`` as ``(color, material, slot)`` in the
    order the print uses them (``("orange", "PLA", "slot A1")``; a part is
    ``""`` when it is not known; the color is the loaded spool's, never the
    one the file was sliced with), ``missing`` for each filament the print
    needs that no loaded slot holds (``"white PLA"``), and ``swaps`` for the
    times a one-spool printer stops for the person to change the filament.
    ``spool`` is the slot a print in one filament is sent from, as its yes
    carries it (:func:`kiln.spool_pick.picked`), and ``color_note`` one
    sentence when that spool is not the color the file names, or when the
    file chooses none on a printer with a filament box.
    A fact that is not known is left empty, never guessed."""

    seconds: int | None = None
    grams: float | None = None
    filaments: tuple[tuple[str, str, str], ...] = ()
    missing: tuple[str, ...] = ()
    swaps: int | None = None
    tool_slot_approval: dict[str, Any] | None = None
    spool: dict[str, Any] | None = None
    color_note: str = ""


#: The longest filament type a print's facts show as it is written.
_MATERIAL_CHARS = 12
#: A filament type as slicers and printers write one (``PLA``, ``PETG-CF``,
#: ``PA6+GF``): capital letters and digits, joined by ``+`` or ``-``.
_MATERIAL_TOKEN = re.compile(r"[A-Z][A-Z0-9]*(?:[+-][A-Z0-9]+)*")
#: The characters a material may hold before it is looked up at all.
_MATERIAL_CHARACTERS = re.compile(r"[A-Za-z0-9+-]+")
#: A slot as Kiln names one (``slot A1``, ``slot 3``, ``slot HT-A``).
_SLOT_WORDS = re.compile(r"slot (?:HT-)?[A-Z0-9]{1,4}")


def facts_material(raw: Any) -> str:
    """A filament's material as an approval shows it: the name Kiln's
    material table gives it (``pla`` is ``PLA``), else the type exactly as
    written when it is a short filament type (``PETG-CF``).  ``""`` for
    anything else: a sentence, words an approval never says, a mark that
    cannot be seen, a line break, a quotation mark, a long run.  A value that
    fails is not shown at all, never a cleaned-up version of it."""
    if not isinstance(raw, str) or len(raw) > _MATERIAL_CHARS or not _MATERIAL_CHARACTERS.fullmatch(raw):
        return ""
    if _NOT_A_NAME.search(raw):
        return ""
    known = ""
    try:
        from kiln.materials import normalize_material_type

        known = normalize_material_type(raw) or ""
    except Exception:  # noqa: BLE001 -- judged by its shape alone
        known = ""
    if known and _MATERIAL_TOKEN.fullmatch(known):
        return known
    return raw if _MATERIAL_TOKEN.fullmatch(raw) else ""


def facts_printer_model(raw: Any) -> str:
    """A printer model as an approval shows it: the name Kiln's catalog gives
    a model id it lists (``bambu_a1`` is ``Bambu Lab A1``).  ``""`` for an id
    the catalog does not list: the caller's own word is never shown."""
    if not isinstance(raw, str) or not raw.strip() or len(raw) > 64 or raw.strip().lower() == "default":
        return ""
    try:
        from kiln.printers.bed_fit import get_printer_display_name

        name = get_printer_display_name(raw.strip())
    except Exception:  # noqa: BLE001 -- an unreadable catalog shows nothing
        return ""
    return name if isinstance(name, str) and name.strip() else ""


def facts_color(hex_value: Any) -> str:
    """A filament's color as an approval shows it: the word Kiln's own color
    table gives a color code (``FF8000`` is ``orange``).  ``""`` for a value
    that is not a color code: a color's name written in a file is never
    shown."""
    try:
        from kiln.ams_routing import COLOR_WORDS, _color_name
        from kiln.color_distance import normalize_hex

        hex6 = normalize_hex(hex_value)
        word = _color_name(hex6) if hex6 else ""
    except Exception:  # noqa: BLE001 -- no color is said
        return ""
    return word if word in COLOR_WORDS else ""


def facts_slot(raw: Any) -> str:
    """A slot as an approval shows it (``slot A1``), or ``""``."""
    return raw if isinstance(raw, str) and _SLOT_WORDS.fullmatch(raw) else ""


def _figure(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if 0 < value < float("inf") else None


def slice_facts_from(
    *,
    seconds: Any = None,
    grams: Any = None,
    filaments: Any = (),
    missing: Any = (),
    swaps: Any = None,
) -> SliceFacts:
    """The one way an approval's :class:`SliceFacts` are made.

    *filaments* are ``(color code, material, slot)`` and *missing*
    ``(color code, material)`` as read from the print file and the printer;
    each part is said through :func:`facts_color`, :func:`facts_material`
    and :func:`facts_slot`, so a word that is not Kiln's own is left out.
    *seconds* and *grams* are kept only as positive numbers, *swaps* only as
    a whole number from 1.  Never raises."""
    said: list[tuple[str, str, str]] = []
    for item in filaments or ():
        try:
            hex6, material, slot = item
        except (TypeError, ValueError):
            continue
        said.append((facts_color(hex6), facts_material(material), facts_slot(slot)))
    needed: list[str] = []
    for item in missing or ():
        try:
            hex6, material = item
        except (TypeError, ValueError):
            continue
        needed.append(_filament_words(facts_color(hex6), facts_material(material), "", with_slot=False))
    seconds_kept = _figure(seconds)
    grams_kept = _figure(grams)
    stops = swaps if isinstance(swaps, int) and not isinstance(swaps, bool) and swaps >= 1 else None
    return SliceFacts(
        seconds=int(seconds_kept) if seconds_kept else None,
        grams=float(grams_kept) if grams_kept else None,
        filaments=tuple(said),
        missing=tuple(needed),
        swaps=stops,
    )


#: How many filaments are named one by one before they are counted instead.
FILAMENTS_NAMED_MAX = 3


def _listed(words: list[str]) -> str:
    return words[0] if len(words) == 1 else ", ".join(words[:-1]) + " and " + words[-1]


def _time_words(seconds: int) -> str:
    minutes = max(1, round(seconds / 60))
    if minutes < 60:
        return f"{minutes} minute{'s' if minutes != 1 else ''}"
    hours, rest = divmod(minutes, 60)
    said = f"{hours} hour{'s' if hours != 1 else ''}"
    return said + (f" {rest} minute{'s' if rest != 1 else ''}" if rest else "")


def _weight_words(grams: float) -> str:
    if grams >= 1000:
        return f"{grams / 1000:.1f}".rstrip("0").rstrip(".") + " kg"
    return f"{max(1, round(grams))} g"


def _filament_words(color: str, material: str, slot: str, *, with_slot: bool) -> str:
    said = " ".join(w for w in (color, material or "filament") if w)
    return f"{said} from {slot}" if with_slot and slot else said


def _colors_only(filaments: tuple[tuple[str, str, str], ...]) -> str:
    """``orange and white PLA``, or ``orange PLA and white PETG`` when the
    plastics differ.  With no color known they are counted: ``3 PLA
    filaments``."""
    materials = {material for _color, material, _slot in filaments}
    if len(filaments) > 1 and not any(color for color, _m, _s in filaments):
        kind = next(iter(materials)) if len(materials) == 1 else ""
        return f"{len(filaments)} {kind + ' ' if kind else ''}filaments"
    if len(materials) == 1 and all(color for color, _m, _s in filaments):
        material = next(iter(materials))
        return _listed([color for color, _m, _s in filaments]) + f" {material or 'filament'}"
    return _listed([_filament_words(c, m, "", with_slot=False) for c, m, _s in filaments])


def slice_facts_words(facts: SliceFacts | None, *, slots: bool = True) -> str:
    """What the print takes and what it prints in, in one sentence:
    ``About 2 hours, 38 g: orange PLA from slot A1, white PLA from slot A2.``
    With *slots* false (a banner or a phone's alert): ``About 2 hours, 38 g,
    orange and white PLA.``  More filaments than :data:`FILAMENTS_NAMED_MAX`
    are counted (``4 colors``; :func:`slots_words` lists them).  A
    one-spool printer's stops for a filament change follow, and with *slots*
    the nozzles a yes to this plate is for.  ``""`` when no fact is known."""
    if facts is None:
        return ""
    about = [w for w in (
        f"about {_time_words(facts.seconds)}" if facts.seconds else "",
        _weight_words(facts.grams) if facts.grams else "",
    ) if w]
    head = ", ".join(about)
    filaments = facts.filaments
    if len(filaments) > FILAMENTS_NAMED_MAX:
        said = ", ".join([*about, f"{len(filaments)} colors"])
    elif len(filaments) == 1:
        item = _filament_words(*filaments[0], with_slot=slots)
        said = f"{head} of {item}" if head else item
    elif filaments:
        if slots and any(slot for _c, _m, slot in filaments):
            said = (f"{head}: " if head else "") + ", ".join(
                _filament_words(c, m, s, with_slot=True) for c, m, s in filaments
            )
        else:
            said = ", ".join([*about, _colors_only(filaments)])
    else:
        said = head
    sentences = [said[:1].upper() + said[1:] + "."] if said else []
    if facts.color_note:
        sentences.append(facts.color_note)
    if slots and (hotends := (facts.tool_slot_approval or {}).get("hotends")):
        from kiln.printers.bambu_nozzle_plan import nozzles_said

        sentences.append(nozzles_said(hotends))
    if facts.swaps:
        sentences.append(f"It stops {facts.swaps} time{'s' if facts.swaps != 1 else ''} for you to change the filament.")
    return " ".join(sentences)


def slots_words(facts: SliceFacts | None) -> str:
    """Each filament and the slot it comes from, for the details of a print
    of more filaments than :data:`FILAMENTS_NAMED_MAX`; ``""`` otherwise."""
    if facts is None or len(facts.filaments) <= FILAMENTS_NAMED_MAX or not any(c or s for c, _m, s in facts.filaments):
        return ""
    return ", ".join(_filament_words(c, m, s, with_slot=True) for c, m, s in facts.filaments)


def missing_words(facts: SliceFacts | None) -> str:
    """``This print needs white PLA, and no loaded slot holds it.``, said
    before the question; ``""`` when every filament is loaded."""
    if facts is None or not facts.missing:
        return ""
    held = "it" if len(facts.missing) == 1 else "them"
    return f"This print needs {_listed(list(facts.missing))}, and no loaded slot holds {held}."


def describe_print_request(
    tool: str,
    *,
    file_name: str,
    printer_name: str | None,
    extra: dict[str, Any] | None = None,
    window_printer: str | None = None,
    fleet_offered: bool = False,
    terminal_available: bool = True,
    file_sha256: str = "",
    slice_facts: SliceFacts | None = None,
    copies: Copies = ONE_COPY,
) -> str:
    """The question a person is actually asked, in their words.

    Written to be answerable on its own: a tool name and a token tell a
    reader nothing about what their printer is about to do.  It names the
    file, the machine, and whatever facts the caller could supply, and it
    is explicit that Kiln is describing the job rather than showing it —
    the alternative is a dialog that implies a preview it cannot render.

    The file is named the way a person names it (:func:`display_name`,
    with *file_sha256* when the door has read the file's bytes), in the
    words of :func:`start_question`.  *printer_name* and *window_printer*
    are shown as given, so a caller that knows the person's name for the
    machine passes that, never Kiln's ``default`` alias.

    *slice_facts* are Kiln's own facts about the print
    (:func:`slice_facts_words`, with each filament's slot): said on the line
    after the question, with a filament no loaded slot holds said before it
    (:func:`missing_words`), and the slots of a print of many colors among
    the rows (:func:`slots_words`).

    *window_printer* is the one machine a "for a while" answer would
    cover.  When given, the question says so and says how the window is
    closed, because a window a person cannot see the edge of is not one
    they agreed to.  *terminal_available* is False on the hosted server,
    where the person has no terminal and the only way to close it is to
    say so.

    *copies* is how many of the part would print, said first.
    """
    where = f" on {printer_name}" if printer_name else " on the default printer"
    lines = [w for w in (missing_words(slice_facts),) if w]
    lines.append(start_question(display_name(file_name, file_sha256=file_sha256), where, copies))
    lines.extend(w for w in (slice_facts_words(slice_facts, slots=True),) if w)
    rows = {**(extra or {}), "slots": slots_words(slice_facts)}
    for key, value in rows.items():
        if value in (None, "", []):
            continue
        label = "Colors" if key == "colours" else str(key).replace("_", " ").strip().capitalize()  # spelling-ok: wire key
        lines.append(f"  {label}: {value}")
    lines.append("")
    lines.append(
        f"Requested by the {tool} tool. Kiln is describing this job, not "
        "showing it — approve only if you know what this file is."
    )
    if window_printer:
        machine = "the default printer" if window_printer == "default" else window_printer
        where = f"on {machine}" + (", or on every printer if you choose that" if fleet_offered else "")
        closing = "by telling your assistant" + (
            f", or with `{kiln_command('consent revoke')}`" if terminal_available else ""
        )
        lines.append("")
        lines.append(
            f"A 'for a while' answer, or a length you type, lets prints start {where} until "
            "then without asking you each time (24 hours at most); each one is still "
            f"previewed first. Close it early at any time {closing}."
        )
    return "\n".join(lines)


def drop_consent() -> None:
    """Drop everything this context holds — the yes, the not-asked note and
    the window outcome.

    For a door that cannot carry a reset token across its own span.  The
    MCP wrapper can: it sets the consent and resets the token in the
    ``finally`` of the one call.  The CLI cannot — the yes is taken in one
    helper (:func:`kiln.cli.print_gate.confirm_print_at_terminal`) and has
    to stand for the rest of the command, which ends somewhere else
    entirely — so the CLI drops the record when the command that earned it
    closes.  Leaving it to the process exiting is the same rule with a
    hole in it: a process that runs a second command hands the first
    command's answer to it.
    """
    _current.set(None)
    _not_asked.set("")
    _window_outcome.set(None)
    _unasked_look.set(None)
    _asked_look.set(None)


def _reset_for_tests() -> None:
    """Drop any consent left in this context."""
    drop_consent()


class _suppress:
    """Tiny local contextlib.suppress(Exception).

    Resetting a ContextVar token from a different context raises, and a
    cleanup path that can raise is a cleanup path that leaks the consent
    it was meant to clear.
    """

    def __enter__(self) -> None:
        return None

    def __exit__(self, exc_type, exc, tb) -> bool:
        return exc_type is not None
