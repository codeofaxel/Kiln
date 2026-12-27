"""One voice for every answer Kiln's servers did not give.

Public Kiln asks Kiln's servers for a handful of things it cannot work out
on its own machine: a tool from the paid-tool manifest, a printer's
head-motion plan, whether a filament-cutter blade is due.  When no answer
comes back, every door used to word the gap its own way -- a raw exception
string, "check the network", a code -- and none of them said which of four
different things had happened.  This module is the one place that decides
WHY there is no answer and the one place that words it, so a person reads
the same sentence whichever door they came through::

    <what is on the line>. Kiln can't <do the thing> right now because
    <cause>, so it <what it won't do>. <safe remedy>, or <fix> and try again.

Four causes, each with its own fix, and nothing else:

``offline``
    This computer has no route to Kiln's servers (no DNS, no network, no
    host).  Fix: reconnect to the internet.
``signed_out``
    No sign-in on this install, or one Kiln's servers no longer accept.
    Fix: sign in.
``unanswered``
    The request went out and nothing usable came back: a timeout on a live
    link, a gateway page, a server that itself said "try again shortly".
    Fix: wait a minute.
``refused``
    Kiln's servers answered, and the answer was no.  The server's own
    sentence is the fix, so it rides whole and nothing is added to it.

The sentence never carries a code and never a system word; the code and
the transport detail ride beside it (:func:`fields`) for anything that
branches on them.  A safety floor that leans on a served answer -- a head
motion, a placement check -- fails CLOSED whichever of the four it was,
and words its refusal through :func:`sentence` so the person learns which
of the four things to do.  Nothing here decides a tier, and nothing here
opens a door: it only says why one stayed shut.

**What is on the line for a manifest tool** is decided by its KIND
(:func:`kind_of_tool`): a verdict that was not given must never read as a
yes, a record that was not written must be told again, a copy that did
not happen leaves the local copy as it was.  The private side's manifest
generator resolves every served tool to a kind at ship time and refuses
to generate one it cannot place; the bundled manifest carries the kind,
and this side derives it the same way when a bundle predates the block.

**A door with a basic answer of its own** asks through :func:`ask_briefly`:
a short wait, and after Kiln's servers leave an ask unanswered, every such
door answers basic at once for a while instead of waiting again.

**Every door to Kiln's servers** in this package is on :data:`HOSTED_DOORS`
with how it words a miss; a test pins the roster against the source, so a
new door cannot ship without deciding what an offline person is told.
"""

from __future__ import annotations

import errno
import http.client
import json
import logging
import math
import re
import socket
import ssl
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

CAUSES = ("offline", "signed_out", "unanswered", "refused")

#: What each cause reads as, and what fixes it.  ``{feature}`` is the
#: served thing in the person's words ("servers", "placement check").
_CAUSE_CLAUSE = {
    "offline": "this computer is offline",
    "signed_out": "Kiln is signed out",
    "unanswered": "Kiln's {feature} didn't answer",
    "refused": "Kiln's {feature} said no",
}
_FIX = {
    "offline": "reconnect to the internet",
    "signed_out": "sign in",
    "unanswered": "wait a minute",
    "refused": "",  # the server's own words carry the fix
}

#: The servers' version floor (HTTP 426): their words name the Kiln it needs,
#: and the fix is this install's own, so the sentence says it.  The servers
#: name the floor with either code; both read the same.
UPDATE_REQUIRED_CODE = "UPDATE_REQUIRED"
UPGRADE_REQUIRED_CODE = "UPGRADE_REQUIRED"
VERSION_FLOOR_CODES = (UPDATE_REQUIRED_CODE, UPGRADE_REQUIRED_CODE)
_UPDATE_FIX = "update Kiln"

#: The one ``signed_out`` that is not a stranger: this install HAD a
#: sign-in and can no longer renew it.  Same cause, and the same fix in
#: substance, but the person is told the truth of it -- the session ran
#: out, and they sign back in.  Worded that way at every door, from the
#: code alone.
SESSION_EXPIRED_CODE = "KILN_SESSION_EXPIRED"
_SESSION_EXPIRED = ("your Kiln session has expired", "sign back in")

#: Plan walls from Kiln's servers: the plan is in the answer's
#: ``required_tier``, or in the code itself.
_PLAN_WALL_CODES = {
    "TIER_REQUIRED": "", "PRO_REQUIRED": "pro", "BUSINESS_REQUIRED": "business",
    "ENTERPRISE_REQUIRED": "enterprise",
}
_PAID_PLANS = ("pro", "business", "enterprise")


def is_plan_wall(code: Any) -> bool:
    """Whether a refusal's *code* is a plan wall from Kiln's servers, as
    they raised it or as said here (:data:`PLAN_NOT_COUNTED_CODE`): it holds
    for the whole call, whatever the call was about."""
    return code in _PLAN_WALL_CODES or code == PLAN_NOT_COUNTED_CODE
#: The code a plan wall reads as for a caller this computer counts as
#: holding that plan: the servers and this computer's record disagree, so
#: the wall's own words (a pitch for a plan the person holds) are not said.
PLAN_NOT_COUNTED_CODE = "PLAN_NOT_COUNTED"


def plan_record_fix(plan: str) -> str:
    """What fixes a *plan* wall the servers raised while this computer's
    record of the sign-in holds that plan."""
    return (
        f"Kiln's servers do not count this computer's sign-in as Kiln {plan.strip().title()}; "
        "signing in again brings this computer's record of the plan up to date"
    )


def _plan_held_here(answer: dict[str, Any], code: str) -> str:
    """The plan a wall in *answer* stands in front of, when this computer
    counts the caller as holding it; ``""`` otherwise (and for any answer
    that is not a plan wall, or names no plan)."""
    if code not in _PLAN_WALL_CODES:
        return ""
    plan = str(answer.get("required_tier") or _PLAN_WALL_CODES[code]).strip().lower()
    if plan not in _PAID_PLANS:
        return ""
    try:
        from kiln.licensing import LicenseTier, check_tier

        held, _why = check_tier(LicenseTier(plan))
    except Exception:  # noqa: BLE001 -- an unreadable plan is not held
        return ""
    return plan if held else ""


#: Wire codes that mean "no sign-in the servers accept" -- this install's
#: own wall, an expired session, and the servers' own answer to a bearer
#: they could not turn into an account.
SIGNED_OUT_CODES = frozenset({
    "KILN_ACCOUNT_NOT_PAIRED", SESSION_EXPIRED_CODE, "ACCOUNT_REQUIRED", "KILN_AUTH_REJECTED",
})
#: Wire codes that are not a ruling on anything: the transport failed, the
#: route was wrong, or the server said in so many words to try again
#: shortly.  A cached answer that was true before one of these is still
#: true after it.  A server that marks its own answer ``retryable`` needs
#: no entry here; the list covers answers that predate that mark.
UNANSWERED_CODES = frozenset({
    "SERVER_UNREACHABLE", "KILN_API_HTTP_ERROR", "NOT_SERVED_HERE", "MACHINE_UNVERIFIABLE", "CAP_UNAVAILABLE",
})

_OFFLINE_ERRNOS = frozenset({
    errno.ENETUNREACH, errno.ENETDOWN, errno.EHOSTUNREACH, errno.EHOSTDOWN, errno.EADDRNOTAVAIL,
})
_UNANSWERED_EXCEPTIONS = (
    ConnectionRefusedError, ConnectionResetError, ConnectionAbortedError, BrokenPipeError,
    http.client.RemoteDisconnected, http.client.BadStatusLine, http.client.IncompleteRead,
    json.JSONDecodeError, ssl.SSLError,
)
_TIMEOUTS = (TimeoutError, socket.timeout)
_DETAIL_LIMIT = 400
#: A used-up allowance is a finished sentence of Kiln's own, and it can end in
#: the safety warning for the job asked about: it is said whole.
_ALLOWANCE_DETAIL_LIMIT = 2000
_PROBE_TIMEOUT_S = 2.0


@dataclass(frozen=True)
class Miss:
    """Why there is no answer: one of :data:`CAUSES`, the wire code that
    said so (beside the sentence, never in it), and the server's own words
    when it gave any."""

    cause: str
    code: str = ""
    detail: str = ""
    #: Seconds until Kiln asks again on its own, for a miss said again from
    #: an earlier ask instead of asked now; 0 when it was asked now.
    retry_after_s: float = 0.0

    def __post_init__(self) -> None:
        if self.cause not in CAUSES:
            raise ValueError(f"not a cause: {self.cause!r}")

    @property
    def no_answer(self) -> bool:
        """Whether the call got no answer: this computer was offline or
        Kiln's servers did not answer.  The same call may get one later, so
        it is worth retrying, and asking again right away only waits again.
        Signed out or refused, the same call gets the same miss until the
        person acts."""
        return self.cause in ("offline", "unanswered")


# ---------------------------------------------------------------------------
# what a manifest tool puts on the line
# ---------------------------------------------------------------------------

#: The kinds a served tool can be, each with what it puts on the line and
#: what "nothing happened" means for it.  ``{tool}`` is the tool's name.
#: The wording is the floor for that kind: a verdict not given is never a
#: yes; a record not written must be told again; a copy that did not run
#: leaves the local copy as it was.
KINDS: dict[str, tuple[str, str]] = {
    "verdict": ("The {tool} tool asks Kiln's servers for a verdict",
                "gave none (treat the answer as unknown, never as a yes)"),
    "made": ("The {tool} tool makes something on Kiln's servers, not on this computer",
             "made nothing"),
    "record": ("The {tool} tool records something on Kiln's servers",
               "recorded nothing (tell Kiln again once it can reach them)"),
    "read": ("The {tool} tool reads from Kiln's servers",
             "has no answer"),
    "sync": ("The {tool} tool copies between this computer and Kiln's servers",
             "copied nothing, and your local copy is as it was"),
    "action": ("The {tool} tool acts through Kiln's servers",
               "sent nothing to any printer and changed nothing"),
    "other": ("The {tool} tool runs on Kiln's servers, not on this computer",
              "did nothing"),
}

#: Name rules, first match wins.  A tool the rules do not place resolves
#: to ``""`` here and to ``other`` at run time; the private side's manifest
#: gate refuses to ship such a tool until someone places it (by name, in
#: its override table), so the run-time fallback is for a bundle that
#: predates the block, never a way to skip the question.
_KIND_RULES: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (kind, re.compile(rx))
    for kind, rx in (
        ("sync", r"^(cloud_|pull_reflog|push_reflog|push_palettes|sync_)"),
        ("verdict", r"^(check|verify|assess|may_i|predict|validate|classify|evaluate|analy[sz]e|explain|compare|"
                    r"diff_|detect|review|audit|food_safety|nozzle_drift|tolerance|estimate|compute|forecast|"
                    r"advise|recommend|suggest|answer|lookup|design_for|design_hole|describe|resolve_template|"
                    r"propose_sourcing|drying_advisor|.*_advisor$|"
                    r"get_(print_confidence|material_warnings|maintenance_prediction|recovery_recommendations|"
                    r"optimal_settings|auto_tuned_settings|calibration_freshness|calibration_health))"),
        ("made", r"^(generate|make|compile|apply|smart_|batch_|auto_|build|render|preview|embed|export|regenerate|split|"
                 r"separate|paint|segment|keep_|recover_texture|derive|prepopulate|hollow|"
                 r"merge_(design|feature|decoration)|rebase|cherry_pick|iterate|rollback|undo|restore|promote|"
                 r"attach|import|add_|deboss|decorate|source_merge|wrap_gcode|change_|design_session|"
                 r"propose_design)"),
        ("record", r"^(record|set_|save|register|create|delete|rename|archive|unarchive|retire|annotate|reply|"
                   r"resolve_comment|reopen|dismiss|sign_|ingest|log_|submit|intake|manage|enable|bisect|remove|"
                   r"revoke|grant|assign|unassign|transfer|backfill|recategorize|prune|cancel_(speed|auto)|"
                   r"confirm_auto|report_issue|billing_delete|refund|reissue|start_subscription|open_billing|"
                   r"kiln_spend_caps|apply_role|setup_team|configure|update)"),
        ("read", r"^(list|get|find|search|show|inspect|read|visualize|visual_diff|fingerprint|tail|summarize|query|"
                 r"usage_summary|billing_|license_status|check_payment|preview_overage|cutter_wear_status|"
                 r"nozzle_wear_status|maintenance_due|abrasive_escalation|decoration_history|"
                 r"design_version_health|github_|best_|cross_)"),
        ("action", r"^(fleet_|pause|resume|cancel|revert|plan_|request_|auto_recover|recover_power|"
                   r"resume_interrupted|emit_test|add_feature_during|decorate_during|deboss_during|"
                   r"apply_mid_print|plan_mid_print|preview_mid_print|start_|stop_|trigger|"
                   r"home|park|wipe|purge|load|unload|set_speed|set_nozzle|set_telemetry|set_operator|set_hooks|"
                   r"set_event|set_approval|remove_approval|ams_)"),
    )
)


def kind_of_tool(name: str, category: str | None = None) -> str:
    """The kind *name* resolves to by rule, or ``""`` when no rule places it.

    Category first where a category is one kind through and through
    (``cloud_sync``), then the name rules in :data:`_KIND_RULES` order --
    a ``check_*`` is a verdict before it is anything else.
    """
    name = str(name or "").strip()
    if not name:
        return ""
    if category == "cloud_sync":
        return "sync"
    for kind, rx in _KIND_RULES:
        if rx.match(name):
            return kind
    return ""


def story_for_tool(name: str, kind: str | None = None, category: str | None = None) -> tuple[str, str]:
    """``(on_the_line, wont)`` for a manifest tool: the manifest's kind when
    the bundle carries one, else the kind derived by name, else ``other``."""
    resolved = kind if kind in KINDS else (kind_of_tool(name, category) or "other")
    on_the_line, wont = KINDS[resolved]
    return on_the_line.format(tool=name), wont


# ---------------------------------------------------------------------------
# reading a refusal: the words a person is shown, and the code
# ---------------------------------------------------------------------------

#: Where an answer keeps its code word once ``error`` holds the sentence.
ERROR_WORD_KEY = "error_word"

#: A code word: runs of letters and digits joined by underscores, no longer
#: than a code is.  An ``error`` that is one is a code, never words.
_CODE_WORD = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)*")
_CODE_WORD_LIMIT = 64

_SIGN_IN_AGAIN = "Kiln's servers didn't accept this computer's sign-in. Sign in to Kiln again, then try again."
_SIGN_IN_UNCONFIRMED = (
    "Kiln couldn't confirm your sign-in just now. That's on Kiln's side, so try again in a moment."
)
_UPDATE_NEEDED = (
    "This Kiln needs an update to continue. Ask your AI app to update Kiln, "
    "which takes a few seconds and one quick restart."
)

#: Words for a refusal that carries no sentence of its own, by its code word
#: (looked up in lower case).
WORDS_FOR_CODE: dict[str, str] = {
    "invalid_bearer": _SIGN_IN_AGAIN,
    "unauthorized": _SIGN_IN_AGAIN,
    "mfa_required": (
        "This needs your two-factor code. Sign in to Kiln again and enter the "
        "code when it asks, then try again."
    ),
    "reauth_required": "Your Kiln sign-in was idle for too long. Sign in again to keep going.",
    "session_expired": "Your Kiln sign-in has ended. Sign in again to keep going.",
    "session_check_unavailable": _SIGN_IN_UNCONFIRMED,
    "sign_in_unavailable": _SIGN_IN_UNCONFIRMED,
    "auth_upstream_unavailable": _SIGN_IN_UNCONFIRMED,
    "plan_unavailable": (
        "Kiln couldn't confirm your plan just now. That's on Kiln's side, so try again in a moment."
    ),
    "terms_required": (
        "Before Kiln can help, please agree to Kiln's Terms of Use: sign in to "
        "your Kiln account on the web and accept them there."
    ),
    "update_required": _UPDATE_NEEDED,
    "upgrade_required": _UPDATE_NEEDED,
}

#: Said for a refusal with no words of its own and no code Kiln has words for.
NO_REASON_GIVEN = (
    "Kiln's servers couldn't do this and didn't say why. Try again in a moment, "
    "and if it happens again, ask your AI app to update Kiln."
)


def code_word(value: Any) -> str:
    """*value* when it is a code word (``"mfa_required"``), else ``""``."""
    if isinstance(value, str) and len(value) <= _CODE_WORD_LIMIT and _CODE_WORD.fullmatch(value):
        return value
    return ""


def _sentence(value: Any) -> str:
    """*value* stripped when it is words for a person (text with a space in
    it), else ``""``."""
    if isinstance(value, str) and any(ch.isspace() for ch in value.strip()):
        return value.strip()
    return ""


@dataclass(frozen=True)
class Refusal:
    """What an answer from Kiln's servers says when it says no, read one way.

    ``code`` is the refusal's code word, ``""`` when it names none.  ``said``
    is the answer's own sentence, ``""`` when it has none.  ``given`` is
    whether the answer carried an error at all.  A door that acts on a
    refusal compares ``code``; a door that shows one shows :meth:`words`.
    Neither reads ``error``, which may hold either.
    """

    code: str = ""
    said: str = ""
    given: bool = False
    #: Every code the answer names, in the order :attr:`code` was chosen.
    codes: tuple[str, ...] = ()

    def words(self, default: str = "") -> str:
        """The sentence a person is shown: :attr:`said`, else Kiln's words
        for the first code it has words for (:data:`WORDS_FOR_CODE`), else
        *default* (the door's own sentence), else :data:`NO_REASON_GIVEN`."""
        known = next((WORDS_FOR_CODE[c.lower()] for c in self.codes if c.lower() in WORDS_FOR_CODE), "")
        return self.said or known or str(default or "").strip() or NO_REASON_GIVEN


def read_refusal(answer: Any) -> Refusal:
    """The :class:`Refusal` in *answer*, the one reader of what Kiln's
    servers said no with.

    The code is read from ``code``, then :data:`ERROR_WORD_KEY`, then an
    ``error`` object's ``code``, then ``error`` itself when it is a code word
    (and the same inside a ``detail`` object).  Its own words are the first
    sentence among ``error``, an ``error`` object's ``message``, an upgrade
    block's ``headline``, ``message`` and ``detail``.  Anything that is not
    an answer reads as no refusal.
    """
    if not isinstance(answer, dict):
        return Refusal()
    error = answer.get("error")
    inner = error if isinstance(error, dict) else {}
    detail = answer.get("detail")
    nested = detail if isinstance(detail, dict) else {}
    upgrade = answer.get("upgrade") if isinstance(answer.get("upgrade"), dict) else {}
    codes = [
        str(answer.get("code") or "").strip(),
        str(answer.get(ERROR_WORD_KEY) or "").strip(),
        str(inner.get("code") or "").strip(),
        code_word(error),
        str(nested.get("code") or "").strip(),
        code_word(nested.get("error")),
    ]
    codes = [c for c in codes if c]
    said = next(
        (s for s in (
            _sentence(error), _sentence(inner.get("message")), _sentence(inner.get("error")),
            _sentence(upgrade.get("headline")), _sentence(answer.get("message")), _sentence(detail),
            _sentence(nested.get("message")), _sentence(nested.get("error")),
        ) if s),
        "",
    )
    return Refusal(
        code=codes[0] if codes else "",
        said=said,
        given=bool(error) or bool(answer.get(ERROR_WORD_KEY)),
        codes=tuple(codes),
    )


def in_words(answer: Any, *, default: str = "") -> Any:
    """*answer* as a person may be shown it.

    A refusal whose ``error`` is a code word gets its sentence there
    (:func:`read_refusal`, else *default*, else :data:`NO_REASON_GIVEN`),
    and the word is kept under :data:`ERROR_WORD_KEY` unless ``code``
    already says it, so a door that acts on it still reads it through
    :func:`read_refusal`.  Every other answer comes back as it is.  A copy,
    never a change to *answer*.
    """
    if not isinstance(answer, dict) or answer.get("success") is True:
        return answer
    word = code_word(answer.get("error"))
    if not word:
        return answer
    out = {**answer, "error": read_refusal(answer).words(default)}
    if str(answer.get("code") or "").strip().lower() != word.lower():
        out.setdefault(ERROR_WORD_KEY, word)
    return out


# ---------------------------------------------------------------------------
# deciding why
# ---------------------------------------------------------------------------


#: The code a bridge's own miss carries when nothing was asked of Kiln's
#: servers: kiln-pro on this computer answered, or failed to.
LOCAL_FAULT_CODE = "NOT_ASKED"


def local_fault(exc: BaseException, *, where: str = "kiln-pro on this computer", code: str = LOCAL_FAULT_CODE) -> Miss:
    """The :class:`Miss` for an exception kiln-pro's code raised in this process.

    The exception is logged here, with its traceback, and the miss says only
    that *where* stopped.  Its text never rides in the miss: on Kiln's servers
    this process answers a remote caller, and an exception can name a path, a
    query or an internal that nobody outside should read.  Every bridge's
    local path words its fault through this one helper.
    """
    logger.warning("%s raised; the caller is told only that it stopped", where, exc_info=(type(exc), exc, exc.__traceback__))
    return Miss("unanswered", code, f"{where} stopped")


def classify_answer(answer: Any) -> Miss | None:
    """The :class:`Miss` an envelope from Kiln's servers amounts to, or
    ``None`` when it is an answer.

    Reads the envelope shapes the served door produces and passes through:
    ``{"status": "error", "code", "error"}``, ``{"success": False, "error":
    {"code", "message"}}``, FastAPI's bare ``{"detail": ...}``, and a
    ``why`` already decided upstream.  An error with no code is not a
    ruling; neither is one the server marked ``retryable``.  A plan wall
    for a plan this computer counts the caller as holding is refused as
    :data:`PLAN_NOT_COUNTED_CODE` with :func:`plan_record_fix`, never the
    wall's own words, whichever door asked.
    """
    if not isinstance(answer, dict):
        return Miss("unanswered", detail="not an answer")
    error = answer.get("error")
    code = str(answer.get("code") or "")
    if isinstance(error, dict):
        code = code or str(error.get("code") or "")
    bare_detail = "detail" in answer and not any(k in answer for k in ("status", "success", "error", "code", "plan"))
    is_error = answer.get("status") == "error" or answer.get("success") is False or bool(error) or bare_detail
    if not is_error:
        return None
    why = answer.get("why")
    limit = _ALLOWANCE_DETAIL_LIMIT if code == "ALLOWANCE_USED_UP" else _DETAIL_LIMIT
    if why in CAUSES and "why_detail" in answer:
        # An envelope that already decided why carries the server's own words
        # in ``why_detail``; its ``error`` is that envelope's whole sentence,
        # which would read as a second sentence inside the door's own.
        raw = answer.get("why_detail")
        text = _in_words(str(raw).strip()[:limit] if isinstance(raw, str) else "", answer)
    else:
        text = read_refusal(answer).said[:limit]
    held = _plan_held_here(answer, code)
    if held:
        # A wall for a plan this computer counts the caller as holding, in
        # whatever words: never the wall's own, which offer that plan.
        return Miss("refused", PLAN_NOT_COUNTED_CODE, plan_record_fix(held))
    if why in CAUSES:
        return Miss(why, code, text)
    if code in SIGNED_OUT_CODES:
        return Miss("signed_out", code, text)
    if bare_detail and not code:
        return Miss("refused", code, text)  # the server spoke, in FastAPI's own shape, and said no
    if not code or code in UNANSWERED_CODES or answer.get("retryable") is True:
        return Miss("unanswered", code, text)
    return Miss("refused", code, text)


def held_plan_wall(answer: Any) -> Miss | None:
    """The miss a plan wall in *answer* reads as when this computer counts
    the caller as holding that plan (:func:`classify_answer`'s own reading),
    else ``None``.  For a door that hands the servers' refusal on as they
    wrote it: a wall is never handed to someone who holds its plan."""
    if not isinstance(answer, dict):
        return None
    miss = classify_answer(answer)
    return miss if miss is not None and miss.code == PLAN_NOT_COUNTED_CODE else None


def _in_words(text: str, answer: dict[str, Any]) -> str:
    """*text* when it is words for a person; otherwise the sentence the
    servers put elsewhere in *answer* (an upgrade block's headline, then its
    ``message``, then its ``detail``), or nothing.  A refusal's ``error`` can
    be a bare code word ("update_required"), which would otherwise end the
    door's own sentence as if it were one."""
    if not text or any(ch.isspace() for ch in text):
        return text
    upgrade = answer.get("upgrade")
    for said in (
        upgrade.get("headline") if isinstance(upgrade, dict) else None,
        answer.get("message"),
        answer.get("detail"),
    ):
        if _sentence(said):
            return _sentence(said)[:_DETAIL_LIMIT]
    return ""


def classify_transport_error(exc: BaseException, *, host: str | None = None, probe: bool = True) -> Miss:
    """Why a request never got an HTTP answer: ``offline`` or ``unanswered``.

    Walks the exception and its ``reason`` / cause chain.  No DNS and no
    route are offline; a refused, reset or half-finished connection is a
    server that did not answer; a timeout is the one ambiguous case, so it
    asks whether this computer can reach *host* at all (:func:`_route_to`)
    before choosing -- unless *probe* is off, when a door that must never
    open a second socket (a preview link) settles for unanswered.  Anything
    unrecognised reads as unanswered -- the claim that asks the person for
    the least.
    """
    cause = _cause_of(exc)
    if cause is None:
        cause = "unanswered" if (not probe or _route_to(host)) else "offline"
    return Miss(cause, code="SERVER_UNREACHABLE", detail=str(exc)[:_DETAIL_LIMIT])


def _cause_of(exc: BaseException | None) -> str | None:
    """``offline`` / ``unanswered`` when the chain says so; ``None`` when a
    timeout leaves it open."""
    timeout_seen = False
    hops = 0
    while isinstance(exc, BaseException) and hops < 8:
        if isinstance(exc, socket.gaierror) or getattr(exc, "errno", None) in _OFFLINE_ERRNOS:
            return "offline"
        if isinstance(exc, _UNANSWERED_EXCEPTIONS):
            return "unanswered"
        if isinstance(exc, _TIMEOUTS):
            timeout_seen = True
        nxt = getattr(exc, "reason", None)
        if not isinstance(nxt, BaseException):
            nxt = exc.__cause__ or exc.__context__
        exc = nxt
        hops += 1
    return None if timeout_seen else "unanswered"


def _route_to(host: str | None) -> bool:
    """Can this computer resolve *host* and open a socket to it?  Asked only
    after a timeout, to tell a slow server from a dead link; the same host
    and port the request just went to, never a third party."""
    name, port = _host_and_port(host)
    if not name:
        return True
    try:
        with socket.create_connection((name, port), timeout=_PROBE_TIMEOUT_S):
            return True
    except OSError:
        return False


def _host_and_port(host: str | None) -> tuple[str, int]:
    if not host:
        return "", 443
    from urllib.parse import urlsplit

    text = str(host).strip()
    if "://" not in text:
        text = f"https://{text}"
    try:
        parts = urlsplit(text)
        name = parts.hostname or ""
        port = parts.port or (80 if parts.scheme == "http" else 443)
    except ValueError:
        return "", 443
    return name, int(port)


# ---------------------------------------------------------------------------
# wording it
# ---------------------------------------------------------------------------


def sentence(
    miss: Miss,
    *,
    feature: str,
    on_the_line: str,
    cannot: str,
    wont: str,
    safe_remedy: str = "",
    then: str = "try again",
) -> str:
    """The one sentence shape, filled in for *miss*.

    *on_the_line* is what is at stake in the person's words ("Homing moves
    bambu_a1's head and presses the nozzle onto the plate"); *cannot* what
    Kiln can't do ("get bambu_a1's own homing sequence"); *wont* what it
    therefore won't do ("won't home bambu_a1"); *safe_remedy* the thing to
    do instead, when there is one; *then* what the fix leads to ("try
    again", "run the pre-flight again").  A refusal appends the server's
    own words whole and offers no fix of its own, because the server named
    it.
    """
    cause, fix = _cause_and_fix(miss, feature)
    if miss.cause == "refused" and not miss.detail:
        cause += " and gave no reason"
        fix = fix or "wait a minute"
    out = f"{_cap(on_the_line).rstrip('. ')}. Kiln can't {cannot.strip()} right now because {cause}, so it {wont.strip().rstrip('.')}."
    if miss.cause == "refused" and miss.detail:
        out += f" {_sentence_of(miss.detail)}"
    remedies = [r for r in (safe_remedy.strip().rstrip("."), f"{fix} and {then.strip().rstrip('.')}" if fix else "") if r]
    if remedies:
        out += f" {_cap(', or '.join(remedies))}."
    return out


def _cause_and_fix(miss: Miss, feature: str) -> tuple[str, str]:
    """What *miss* reads as, and what fixes it.  A no-answer said again
    from an earlier ask says so, and the wait is the real one."""
    if miss.cause == "signed_out" and miss.code == SESSION_EXPIRED_CODE:
        return _SESSION_EXPIRED
    cause, fix = _CAUSE_CLAUSE[miss.cause].format(feature=feature), _FIX[miss.cause]
    if miss.cause == "refused" and miss.code in VERSION_FLOOR_CODES:
        fix = _UPDATE_FIX
    if miss.cause == "unanswered" and miss.retry_after_s > 0:
        cause += " when last asked"
        fix = f"wait about {_minutes(miss.retry_after_s)}"
    return cause, fix


def _minutes(seconds: float) -> str:
    """*seconds* as whole minutes, rounded up, never fewer than one."""
    whole = max(1, math.ceil(seconds / 60))
    return f"{whole} minute" if whole == 1 else f"{whole} minutes"


#: Said after the fix to someone this install has never signed in for.
FREE_ACCOUNT_NOTE = " (a free account is enough)"
#: Signed-out codes from someone who already has an account: a session that
#: ran out, and a sign-in Kiln's servers would not take.
_HAS_AN_ACCOUNT = frozenset({SESSION_EXPIRED_CODE, "KILN_AUTH_REJECTED"})


def free_account_note(miss: Miss | None) -> str:
    """:data:`FREE_ACCOUNT_NOTE` when *miss* is someone who never signed in,
    to end a free answer's *then* with; ``""`` for every other miss,
    including an account whose session ran out or was not taken."""
    if isinstance(miss, Miss) and miss.cause == "signed_out" and miss.code not in _HAS_AN_ACCOUNT:
        return FREE_ACCOUNT_NOTE
    return ""


def clause(miss: Miss, *, feature: str, cannot: str, then: str = "try again") -> str:
    """The same content as a clause that follows "because": no capital, no
    full stop, the cause in brackets and the fix after a semicolon.  For a
    door whose answer already has a sentence and only needs the why."""
    cause, fix = _cause_and_fix(miss, feature)
    if miss.cause == "refused":
        cause = f"{cause}: {miss.detail.rstrip('. ')}" if miss.detail else f"{cause} and gave no reason"
        if miss.code not in VERSION_FLOOR_CODES:
            fix = "" if miss.detail else "wait a minute"
    out = f"Kiln can't {cannot.strip()} right now ({cause})"
    if fix:
        out += f"; {fix} and {then.strip().rstrip('.')}"
    return out


def fields(miss: Miss | None) -> dict[str, Any]:
    """The machine-readable twin of the sentence, to splat beside it, with
    ``retry_after_s`` (whole seconds) for a no-answer said again."""
    if miss is None:
        return {}
    out = {"why": miss.cause, "why_code": miss.code, "why_detail": miss.detail}
    if miss.retry_after_s > 0:
        out["retry_after_s"] = math.ceil(miss.retry_after_s)
    return out


# ---------------------------------------------------------------------------
# asking briefly, for a door with a basic answer of its own
# ---------------------------------------------------------------------------

#: How long an ask waits, at most, when the door asking has a basic answer of
#: its own to give instead.
CONSULT_TIMEOUT_S: float = 4.0
#: After Kiln's servers leave such an ask unanswered, how long every such ask
#: leaves them alone and gives its basic answer at once.
SERVICE_BACKOFF_S: float = 300.0

_service_down_until: float = 0.0
_service_down_miss: Miss | None = None


def ask_briefly(ask: Callable[[float], Any], *, host: str | None = None) -> tuple[Any, Miss | None]:
    """Ask Kiln's servers once, for a door that has a basic answer of its own.

    *ask* makes the request, waiting at most the seconds it is handed
    (:data:`CONSULT_TIMEOUT_S`), and returns what came back.  The result is
    ``(what came back, None)`` when the servers gave any answer at all (an
    answer, a refusal, a sign-in wall: the door reads it), or ``(None,
    miss)`` when none came: this computer offline, or the servers silent.
    An *ask* whose own time ran out before the servers had their chance
    returns the door's own mark for that, which comes back the same way: it
    is not their silence, and nothing is left alone for it.

    Once the servers leave an ask unanswered, every ask made through here
    gets that miss at once for :data:`SERVICE_BACKOFF_S`, said with the time
    left before Kiln asks again (:attr:`Miss.retry_after_s`): a hung server
    costs one short wait, not one per door.  An offline computer, a sign-in
    and a refusal are asked again at once, since each answers at once and
    the change that fixes it is the person's.  *host* is where the request
    went, to tell offline from silent.  Never raises.
    """
    wait = _service_down_until - time.monotonic()
    if wait > 0:
        last = _service_down_miss or Miss("unanswered", code="SERVER_UNREACHABLE")
        return None, Miss(last.cause, last.code, last.detail, retry_after_s=wait)
    try:
        answer = ask(CONSULT_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001 -- the network is a miss, never a traceback
        logger.debug("served ask failed", exc_info=True)
        return None, _no_answer(classify_transport_error(exc, host=host))
    if isinstance(answer, dict) and answer.get("code") == "SERVER_UNREACHABLE":
        return None, _no_answer(classify_answer(answer) or Miss("unanswered", code="SERVER_UNREACHABLE"))
    return answer, None


def _no_answer(miss: Miss) -> Miss:
    """*miss*, after leaving Kiln's servers alone for a while when it is
    their silence (:func:`ask_briefly`)."""
    global _service_down_until, _service_down_miss
    if miss.cause == "unanswered":
        _service_down_until = time.monotonic() + SERVICE_BACKOFF_S
        _service_down_miss = miss
    return miss


# ---------------------------------------------------------------------------
# the served door's own envelopes
# ---------------------------------------------------------------------------


def envelope_for_transport(
    tool_name: str, exc: BaseException, *, host: str | None = None, kind: str | None = None,
) -> dict[str, Any]:
    """The error envelope for a request that got no HTTP answer at all."""
    miss = classify_transport_error(exc, host=host)
    return {
        "status": "error",
        "success": False,
        "error": _tool_sentence(tool_name, miss, kind),
        "code": "SERVER_UNREACHABLE",
        "tool": tool_name,
        **fields(miss),
        "transport": str(exc)[:_DETAIL_LIMIT],
    }


#: How Kiln's servers start the 404 for a tool they do not have.
_UNKNOWN_TOOL = "Unknown tool:"
#: What a miss carries for such a tool, in place of the servers' words.
_NOT_SERVED_HERE_DETAIL = "these servers do not have that answer yet"


def envelope_for_http(tool_name: str, status: int, body: Any, *, kind: str | None = None) -> dict[str, Any]:
    """The envelope for an HTTP error answer.

    A body that already is an error envelope (a code and a sentence of the
    server's own) comes back as the server built it, except that an
    ``error`` holding a code word gets the person's sentence there and the
    word is kept (:func:`in_words`; with no words of its own, the door's
    sentence for the miss).  FastAPI's bare ``{"detail": ...}`` and a body
    that is not JSON at all are worded here.  A 404 for a tool the servers
    do not have is no answer, never a ruling, and its words (the tool's
    name) are not repeated.
    """
    if isinstance(body, dict) and any(k in body for k in ("status", "success", "error", "code")):
        return tool_answer_in_words(tool_name, body, kind=kind)
    detail = ""
    if isinstance(body, dict):
        raw = body.get("detail")
        detail = raw if isinstance(raw, str) else (json.dumps(raw) if raw is not None else "")
    if status == 401:
        miss = Miss("signed_out", "KILN_AUTH_REJECTED", detail)
    elif status == 404 and detail.startswith(_UNKNOWN_TOOL):
        # The servers do not have this tool (yet): nobody ruled on the ask,
        # and the tool's name is not words for a person.
        miss = Miss("unanswered", "NOT_SERVED_HERE", _NOT_SERVED_HERE_DETAIL)
    elif status >= 500:
        miss = Miss("unanswered", "KILN_API_HTTP_ERROR", detail)
    elif status == 429:
        miss = Miss("refused", "ALLOWANCE_USED_UP", detail)
    else:
        miss = Miss("refused", "KILN_API_HTTP_ERROR", detail)
    out: dict[str, Any] = {
        "status": "error",
        "success": False,
        "error": _tool_sentence(tool_name, miss, kind),
        "code": miss.code,
        "tool": tool_name,
        "http_status": int(status),
        **fields(miss),
    }
    if miss.cause == "signed_out":
        # The same agent-addressed fields every other sign-in refusal carries.
        from kiln.tiers_and_terms import signin_hint_fields

        out.update(signin_hint_fields())
    return out


def tool_answer_in_words(tool_name: str, answer: Any, *, kind: str | None = None) -> Any:
    """A served tool's *answer* as a person may be shown it (:func:`in_words`):
    a refusal whose ``error`` is a code word and that has no words of its own
    gets the tool's sentence for its miss.  Every other answer as it is."""
    if not isinstance(answer, dict) or answer.get("success") is True or not code_word(answer.get("error")):
        return answer
    miss = classify_answer(answer) or Miss("refused")
    return in_words(answer, default=_tool_sentence(tool_name, miss, kind))


def _tool_sentence(tool_name: str, miss: Miss, kind: str | None = None) -> str:
    on_the_line, wont = story_for_tool(tool_name, kind)
    return sentence(miss, feature="servers", on_the_line=on_the_line, cannot="run it", wont=wont)


# ---------------------------------------------------------------------------
# the roster of doors to Kiln's servers
# ---------------------------------------------------------------------------

#: Every module in this package that reaches Kiln's servers, and how it
#: words a miss.  ``served_answer``: through :func:`sentence` / :func:`clause`
#: (a feature a person asked for).  ``own_vocabulary``: a door whose reasons
#: are its own sentences already, reviewed on their own (the sign-in doors
#: themselves; the browser stage link, whose fallback is the local stage).
#: ``infrastructure``: best-effort mirrors with a local record as the floor,
#: where no person is waiting on the answer.  A module that reaches the
#: servers and is not here fails ``tests/test_hosted_doors_roster.py`` --
#: the question "what is an offline person told?" is answered at the
#: moment the door is added, not found later.
HOSTED_DOORS: dict[str, tuple[str, str]] = {
    "kiln.server": ("served_answer", "the paid-tool manifest stubs and the served door every bridge uses"),
    "kiln.served_public": ("served_answer", "public design and analysis tools a signed-in install runs on Kiln's servers; a miss runs the tool here and says why once per cause"),
    "kiln._pro_motion_bridge": ("served_answer", "head-motion plans; a miss is worded by the Bambu doors"),
    "kiln.printers.motion_walk": ("own_vocabulary", "owner-walked home and park, one step per ask; a refusal or a miss is said in the walk's own words and nothing is sent"),
    "kiln._pro_cutter_bridge": ("served_answer", "blade status for the pre-flight; cut reports are fire-and-forget"),
    "kiln._pro_nozzle_bridge": ("served_answer", "the pre-print nozzle-life verdict for the pre-flight, a start and a slice; the nozzle on record, for the pre-flight's comparison and for the size a check or a slice runs with"),
    "kiln._pro_placement_bridge": ("served_answer", "the plate-clearance verdict for slicing beside a part left on the plate"),
    "kiln._pro_color_swap_bridge": ("served_answer", "the spool swap plan for a file of several filaments on a printer that holds one spool; a miss adds no stops, says the file still prints in one color, and a slice asked for the swaps makes no file"),
    "kiln._pro_adaptive_bridge": ("served_answer", "Kiln's adaptive slicing settings tuned to one material, the layer plan built from them and the list of materials it tunes, free at every plan, asked per call and kept nowhere; a miss plans with generic settings worked out from the nozzle size, marks the answer basic and says why in one line, never as tuned"),
    "kiln._pro_speed_plan_bridge": ("served_answer", "the speeds Kiln chooses by height for a slice asked with them, or for a running print asked with them; a miss slices nothing, or starts no schedule, and says which of the four it was, and the person's own ranges and schedules never come here"),
    "kiln._pro_cost_bridge": ("served_answer", "cost intelligence for a print file's estimate; the estimate itself is the floor"),
    "kiln._pro_melt_bridge": ("served_answer", "a printer's own melt rates for a slice; the material's cautious figure is the floor"),
    "kiln._pro_material_rules_bridge": ("served_answer", "whether a material meets the rules a part must meet; a miss judges no requirement met"),
    "kiln._pro_environment_bridge": ("served_answer", "whether one material suits where a part will live, free on every plan for a signed-in account and kept nowhere; a miss gives no verdict and the door says the part is unchecked for that environment, never that it is recommended"),
    "kiln._pro_ironing_bridge": ("served_answer", "Kiln's notes on ironing a slice that irons, with an account, part of them in Kiln Pro, and for the fleet report what ironing adds across the print queue, in Kiln Business; kept nowhere; a miss leaves the slice or the report as it is and says why in one line"),
    "kiln._pro_slicer_advice_bridge": ("served_answer", "whether another slicer on this computer suits one job better than the one the person chose, free on every plan with an account and kept nowhere; a miss leaves the slice and its message as they are and is recorded in the slice's own field"),
    "kiln._pro_file_weight_bridge": ("served_answer", "the filament weight of a G-code file from another slicer, free with an account; a miss leaves the weight out, sends the file anyway and says why in one line"),
    "kiln._pro_substitution_bridge": ("served_answer", "which filaments can stand in for one material, ranked with their trade-offs, free on every plan for a signed-in account and kept nowhere; a miss lists the same family from the bundled catalog, unranked and with no score, trade-off or price, names no best, and says why in one line"),
    "kiln._pro_fault_bridge": ("served_answer", "what one printer fault code means and how to clear it; a miss keeps the code's family line and says why once"),
    "kiln._pro_leveling_bridge": ("served_answer", "the next step of a bed leveling and its verdict, free on every plan for a signed-in account and kept nowhere; a miss sends the one plain leveling command, answers unconfirmed and says why, never leveled"),
    "kiln._pro_ams_bridge": ("served_answer", "the check an AMS dryer START passes before it is sent; a miss sends nothing, and a stop never needs it"),
    "kiln.start_narrative": ("served_answer", "what one Bambu model's print start looks like; a miss keeps the generic line and says why instead of pointing at a sign-in the install already has"),
    "kiln._pro_guide_bridge": ("served_answer", "one step of the maker's repair guide; a miss points at the maker's own pages and never claims the maker has no guide"),
    "kiln.plugins.consumer_tools": ("served_answer", "an order's tax, worked out by Kiln's servers alone on an install with no tax engine; a miss gives no figure and says why, never a plan wall"),
    "kiln.plugins.enterprise_tools": ("served_answer", "what extra printers add to the bill on the account's plan, worked out by Kiln's servers; a miss shows the printer count with no figure and says why once"),
    "kiln.plugins.fleet_tools": ("served_answer", "fleet routing, and the plate room beside printer suggestions, on an install without the router; a miss routes nothing and leaves room unknown, said once"),
    "kiln._pro_fleet_fill_bridge": ("served_answer", "copies of one part across the printers (Kiln Business), worked out from the plates the install reads and kept nowhere; a miss plans and queues nothing and points at one printer's copies"),
    "kiln._pro_camera_bridge": ("served_answer", "whether a printer model ships with a camera, for always allow; a miss asks the person instead"),
    "kiln._pro_print_video_bridge": ("served_answer", "a video of a print made on this computer from its camera's pictures, free with an account: whether to ask, whether to take pictures and how to make the video; a miss as a print starts films only a printer the person said yes for, a miss as it ends keeps the pictures for the next try, each said once in the words Kiln's servers gave with their last answer, and where nobody said yes a miss films nothing and says nothing"),
    "kiln._pro_fetch_bridge": ("served_answer", "which of a printer's own files to copy onto this computer for the purpose the person names, free on every plan for a signed-in account and kept nowhere; a miss copies nothing and says why once"),
    "kiln._pro_catalog_bridge": ("served_answer", "one printer's catalog record (limits, variants, spec sheet) at setup, kept on this computer; a miss is the record last kept, else the generic floor, said once at setup"),
    "kiln._pro_decoration_bridge": ("served_answer", "a saved decoration's memory (what printed well, versions, rollback), worked out on Kiln's servers and written into the decoration's own folder; a miss changes nothing on disk, and applying uses the standard settings"),
    "kiln._pro_material_bridge": ("served_answer", "one material's catalog record (a family's brand figures) the first time a door asks, kept on this computer; a miss is the record last kept, else the family's own range for a brand, each door saying why"),
    "kiln._pro_fleet_materials_bridge": ("served_answer", "a material answer across several machines (Kiln Business), from the rows the install sends and kept nowhere; a miss gives no cross-machine answer and says why, and one machine's own answer is never asked for"),
    "kiln._pro_print_fix_bridge": ("served_answer", "Kiln Pro's filament for a print refused because the printer cannot melt the one chosen: the closest ones it can melt, checked against the part's saved goal, asked only when the signed-in plan includes Kiln Pro and kept nowhere; a miss says why once and the refusal stands with the filaments the printer runs, never a filament Kiln did not check. The same door says whether a loaded filament suits the part's saved goal when the one a print needs is not loaded, asked at every signed-in plan for a filament that would be unsafe for the part; a miss is said beside the offer, which keeps its hedge"),
    "kiln._pro_material_pick_bridge": ("served_answer", "Kiln's material pick for one part on every signed-in plan (Kiln Pro's own pick when the plan includes it), kept nowhere; a miss picks nothing: it lists the plastics the printer can melt with the part's cautions and says why"),
    "kiln._pro_routing_bridge": ("served_answer", "the material pick for an intent and the material list behind it, free at every plan and kept nowhere; a miss picks nothing, lists the plastics the printer can melt (or each material's name and category) with the food and skin cautions, and says why once"),
    "kiln._pro_material_pairing_bridge": ("served_answer", "whether two materials share one dual-extrusion print, and the multi-material check a compose makes; a miss answers from the nozzle temperature ranges alone, marked basic, never says a pair is compatible, still refuses the pairs that must never share a print and purges conservatively"),
    "kiln._pro_finishing_bridge": ("served_answer", "how to finish, paint and strengthen a print in one plastic, and that plastic's strengthening tips for the print diagnostic, free on every plan for a signed-in account and kept nowhere; every technique named carries its safety note, and a miss still names each finish of the plastic with its safety note from the bundled cautions table (one general step with its note for a plastic not listed), marked basic, gives the diagnostic no tip and says why in one line, never a tool, paint or strength figure"),
    "kiln._pro_material_properties_bridge": ("served_answer", "one material's fuller record beyond the public floor, its printing temperatures included, free with a free account, asked one material at a time and kept on this computer for a week while it is signed in; a miss answers with the floor, never as the whole record, and says in one sentence why and how to get it: a slice takes its temperatures from the slicer's own preset for the plastic and says so, or slices nothing when the slicer keeps none; a filament load with no temperature given heats nothing; a start, a route and a check say the temperature check was not made, never that it passed"),
    "kiln._pro_material_limits_bridge": ("served_answer", "one plastic's design limits (how steep a face may lean, how far a bridge may span, how thin a wall and a pin may go) for every design check, the printability check and a slice's support threshold, free at every plan, asked per plastic and scenario and kept for the process; a miss checks against the general figures, marks them general, says why once per cause and never calls them the plastic's own. Also what Kiln's own slice keeps at a nozzle (the thinnest wall and pin), for the printability check's stop on a feature the slice leaves out, asked per nozzle with no plastic named; a miss stops nothing, warns from the general minimum wall about the thin walls and pins the slice may leave out, and says in one line why and how to get Kiln's exact check"),
    "kiln._pro_printability_bridge": ("served_answer", "Kiln Pro's printability check of one part, asked through the served analyze_printability door only when the signed-in plan includes it, kept per file for the process; a miss keeps the check made on this computer, every report carries why, and the verdict says it in words once a session"),
    "kiln._pro_which_design_bridge": ("served_answer", "which design saved here the words of a call mean, when they are not its id, free with an account and kept nowhere; a miss keeps the file in no design, says why, and the step runs as it was called"),
    "kiln._pro_spool_pick_bridge": ("served_answer", "which loaded spool each color takes for a print a permission lets start with nobody asked, free with an account; a miss picks nothing and the person is asked about that print, never a guess"),
    "kiln._pro_stands_bridge": ("served_answer", "whether a part stays put on the plate while it prints, free with an account; a miss leaves the part not checked and says which of the four it was and the fix at every door that asks (the orientation check, the print pipelines, the design check, the print-failure prediction, the printability report and its brim decision, the structural analysis and the base plate it adds), never that it is stable; with no answer a rough look at the part's outer size stands in (kiln.stays_put_rough), which never calls a part stable; an answer is kept for this run of Kiln so one file is sent up once however many doors ask about it, and a miss is never kept; a file the servers cannot judge is said in their words and is never a pass"),
    "kiln._pro_orientation_bridge": ("served_answer", "Kiln Pro's order of one part's print poses, asked once per part only when the signed-in plan includes it and kept nowhere; a miss ranks by bed contact; auto_orient_model names the cause on every miss and says why in words once a session, and the stability check and the design audit, which rank poses too, take the floor quietly"),
    "kiln._pro_decorate_bridge": ("served_answer", "what Kiln's servers add to a decoration: a depth raised to one that shows (everyone), a recess under a bottom-face decoration (Kiln Pro, asked only when the signed-in plan includes it), a QR code for a part (Kiln Pro) and the reading of a drawing (everyone); a miss carves here as always and says why once, and a QR code writes nothing and says which of the four it was"),
    "kiln._pro_arrival_pose_bridge": ("served_answer", "which way up a model that just arrived stands, free at every tier, asked once per arrival and kept nowhere; a miss shows the part exactly as it arrived and says why"),
    "kiln._pro_recovery_bridge": ("served_answer", "Kiln Pro's plan for one failed print (session plan with its G-code, or fix plan), asked only when the signed-in plan includes it and kept nowhere; a miss answers with the safe floor and says why once"),
    "kiln._pro_load_bridge": ("served_answer", "what one part can carry, asked per part and kept nowhere; a miss gives no figure and the door says the part is unchecked, never that it holds"),
    "kiln._pro_assembly_bridge": ("served_answer", "an assembly's moving joints posed through their ranges (every plan, all of a validation's joints in one request), which of a composed assembly's parts print as one piece (every plan, in that same request; a miss leaves the pieces unsaid, says why once in the compose reply, and the 3D stage shows the file the way it shows any other) and Kiln Pro's answers for its joints (the glue for a glued joint, the hole a machine screw threads into, the gap for parts that move; only when the signed-in plan includes Kiln Pro), each asked once per validation; a miss leaves the joints unswept and checked against the standard rules only, says why once and that each moving joint's gap was not checked, never that they pass, and a paying caller is never pitched the plan they hold"),
    "kiln._pro_mechanism_bridge": ("served_answer", "a mechanism declared on an assembly record played through one cycle at compose (every plan, once per compose): each part's pose at each driver pose, each slide's stroke, and whether any two parts meet, kept beside the composed file; a miss shows the parts as modelled, says nothing about where they meet and says why once, never that they are clear"),
    "kiln._pro_relief_bridge": ("served_answer", "the sculpted relief for a photo pressed into a part, free at every tier; a miss carves the basic relief here and the decoration's reply says so once"),
    "kiln._pro_simplify_bridge": ("served_answer", "a mesh simplified on Kiln's servers, free on every plan, on an install with no simplifier of its own: the file goes up and the simplified file comes back; a miss writes nothing, leaves the file as it was and says which cause it was, never that the mesh was simplified"),
    "kiln._pro_watch_plan_bridge": ("served_answer", "when to look at a print that just started, asked once per start with the file the printer will run; a miss keeps the plan built on this computer and says once that it is the basic one and why, a plan still on its way when the start answers is said as coming and goes to the print's clock when it arrives, a person who never signed in is told nothing, and a start is never held or failed for it"),
    "kiln._pro_print_warning_bridge": ("served_answer", "the failure warning while Kiln watches a print, on an install without kiln-pro: the printer's current reading every 30 seconds, judged on Kiln's servers; a miss is a print not being warned about, worded once in the watch and never read as clear"),
    "kiln._pro_goal_bridge": ("served_answer", "a model made on this computer joining the goal it names, in the person's Kiln account: the model goes up, the goal records it with where it came from and compares it with the goal's pictures; a miss says the make stands, was not added to the goal and was not compared, never joined or matching; a model from outside Kiln that names no goal opens one there the same way (the goal is kept, never the model), an install never signed in is told in one line what signing in keeps, and a miss says the model is here and was not recorded; a model Kiln made here that names no goal opens one from the tool that made it, its fingerprint and the call's naming words, cleaned and capped, never the model or its source: a miss leaves the make as it was and says once per session what was not done, never that no safety note applies"),
    "kiln._pro_goal_material_bridge": ("served_answer", "the filament a saved goal's part printed in, told to the goal in the person's account as the print starts, free at every tier; a door that named the goal says a miss once in its reply and the print runs as started, a start no door waits on records nothing on a miss"),
    "kiln._pro_order_bridge": ("served_answer", "ordering a print from a print service on an install with no order service of its own (materials, a quote, placing, tracking and cancelling an order, the order history), kind action: a quote not given is no quote and an order not placed is said so, never read as placed; the servers' own refusal rides whole with its details"),
    "kiln._pro_limits_bridge": ("served_answer", "one step of the printer session's second lesson (a test print made, its sliced files read, the person's readings kept, what is on record said back), free with an account and kept in it; a miss keeps nothing, says which of the four it was once in the session's own words, and the session stays where it was so the same step can be asked again"),
    "kiln._pro_printer_checkin_bridge": ("infrastructure", "one question about a printer, asked for after a print ends on it and never by the person; a miss of any cause (offline, signed out, no answer, refused) asks nothing and says nothing, keeps what was kept, and the next ending asks again"),
    "kiln.history_courier": ("served_answer", "design history pushed to, pulled from and cloned out of the person's account; a miss moves nothing and the history on this computer is untouched"),
    "kiln.stage_link": ("served_answer", "browser stage links; the four served causes word through here, the local stage is the floor"),
    "kiln.stage_cache": ("infrastructure", "the stage document upload behind stage_link; its refusals surface through stage_link"),
    "kiln.monitor_twin": ("infrastructure", "print twins pushed best-effort; the local monitor is the floor"),
    "kiln.bridge_client": ("own_vocabulary", "opt-in web control relay; reconnects and reports its state file"),
    "kiln.community_sync": ("infrastructure", "community aggregates; a generation never claims them, local knowledge is the floor"),
    "kiln.terms": ("infrastructure", "terms acceptance mirrored to the account; the local record is the only gate"),
    "kiln.usage_ledger": ("infrastructure", "usage counts flushed later; nothing waits on it"),
    "kiln.heartbeat": ("infrastructure", "the daily install heartbeat; never user-facing"),
    "kiln.auth_session": ("own_vocabulary", "token refresh; its states word the sign-in doors"),
    "kiln.cli.auth_commands": ("own_vocabulary", "kiln signin / pair / signout: the sign-in doors themselves"),
    "kiln.cli.spend_caps_commands": ("own_vocabulary", "spend caps CLI: a terminal door with its own errors"),
    "kiln.plugins.tier_diagnostic_tools": ("infrastructure", "names the host in prose only; reads local state"),
    "kiln.runtime_env": ("infrastructure", "names the host in prose only"),
    "kiln.cli.app_wiring": ("infrastructure", "names the connector addresses the installer writes into an AI app's settings; it asks the servers nothing"),
    "kiln.errors": ("infrastructure", "names the host in prose only"),
    "kiln.api_device": ("infrastructure", "device headers for the served door; sends nothing itself"),
}


# ---------------------------------------------------------------------------
# small text helpers
# ---------------------------------------------------------------------------

_IDENTIFIER_FIRST = re.compile(r"^[a-z0-9]+_[a-z0-9_]*\b")


def _cap(text: str) -> str:
    """Capitalise the first letter, unless the sentence opens with an
    identifier (``printer_id must ...``), which keeps its spelling."""
    text = text.strip()
    if not text or _IDENTIFIER_FIRST.match(text):
        return text
    return text[:1].upper() + text[1:]


def _sentence_of(text: str) -> str:
    text = _cap(text)
    return text if text.endswith((".", "!", "?")) else f"{text}."


__all__ = [
    "CAUSES",
    "CONSULT_TIMEOUT_S",
    "ERROR_WORD_KEY",
    "FREE_ACCOUNT_NOTE",
    "HOSTED_DOORS",
    "KINDS",
    "LOCAL_FAULT_CODE",
    "Miss",
    "NO_REASON_GIVEN",
    "Refusal",
    "SESSION_EXPIRED_CODE",
    "SIGNED_OUT_CODES",
    "SERVICE_BACKOFF_S",
    "UNANSWERED_CODES",
    "VERSION_FLOOR_CODES",
    "WORDS_FOR_CODE",
    "ask_briefly",
    "classify_answer",
    "classify_transport_error",
    "clause",
    "code_word",
    "envelope_for_http",
    "envelope_for_transport",
    "fields",
    "free_account_note",
    "in_words",
    "kind_of_tool",
    "local_fault",
    "read_refusal",
    "sentence",
    "story_for_tool",
    "tool_answer_in_words",
]
