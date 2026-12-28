"""Terms of use acceptance tracking.

Stores acceptance state in the SQLite settings table — the local floor, and the
only gate for a no-account install.  When the install has a hosted-API bearer
(a paired sign-in), acceptance is also mirrored to the account
so it is honored across the user's devices and surfaces (web, MCP, CLI).  The
current terms version is bumped whenever TERMS_OF_USE.md changes materially; a
version mismatch triggers re-acceptance.
"""

from __future__ import annotations

import contextlib
import os
import time

from kiln import plain_words as _plain_words
from kiln.api_device import client_headers
from kiln.cli_command import kiln_command

# The header of the document at kiln3d.com/terms carries its own page
# version, which moves on every published edit.  THIS
# constant moves only for a change material enough to ask every user to
# accept again (Terms §22.1): bumping it re-prompts every install and account.
_CURRENT_TERMS_VERSION = "3.3"

_SETTINGS_KEY_VERSION = "terms_accepted_version"
_SETTINGS_KEY_TIMESTAMP = "terms_accepted_at"
# How the person agreed on this install, kept beside the agreement so that an
# install that agreed BEFORE it was signed in can hand the account the real
# record later (see :func:`sync_to_account`), not a guess.
_SETTINGS_KEY_METHOD = "terms_accepted_method"
_SETTINGS_KEY_VERBATIM = "terms_accepted_verbatim"

_TERMS_SUMMARY = """\
  By using Kiln, you're agreeing to a few things:

  1. Safety stays with you. Kiln's checks lower the risk of a print
     going wrong — they don't remove it. Supervise what an AI agent
     runs on your printer, and don't run prints unattended without
     smoke/fire precautions.
  2. What you make is yours — and your responsibility. You own your
     designs and outputs, and you're responsible for following the
     laws that apply to you. Kiln itself doesn't monitor or restrict
     your files, though the AI assistant you use may decline a
     request under its own policies.
  3. Free is for personal projects. Pro adds selling prints of your
     own designs. Fulfilling client and custom orders is a
     Business-tier feature.
  4. Fees are shown up front. Fulfillment orders carry an
     orchestration fee of 5% of the print price or $1, whichever is
     more, capped at $200: none on your first order, or on Pro's
     first 3 each month. Printing on your own printer is always
     free.
  5. Third parties set their own rules. Marketplaces and fulfillment
     partners are governed by their terms, not Kiln's.
  6. Kiln is provided "as is", without warranty.

  Please read the full Terms before you accept: https://kiln3d.com/terms
  Privacy policy: https://kiln3d.com/privacy"""


# Forcing function: this marker MUST equal _CURRENT_TERMS_VERSION (enforced by
# test_summary_reviewed_for_current_version).  When you bump the terms version,
# that test stays red until you have re-read _TERMS_SUMMARY above AND the
# matching acceptance copy on the other surfaces -- the web sign-up and the MCP
# first-run gate -- updated whatever materially changed, then set this to match.
# It makes "did we refresh every place the user accepts the terms?" a conscious
# step on every change instead of something we remember to do by luck.
_SUMMARY_REVIEWED_FOR_VERSION = "3.3"


# --- Account-scoped acceptance (honored across the user's devices) ----------
#
# The local record above is the floor: authoritative, fast, offline-safe, and
# the ONLY gate for a no-account install.  When this install has a hosted-API
# bearer (a paired sign-in), acceptance is ALSO mirrored to the
# account so it is honored on the user's other devices and surfaces.  All of it
# is best-effort — a network failure never blocks accepting or using Kiln; the
# local record carries the user through.

_SETTINGS_KEY_SERVER_CHECK = "terms_server_checked_at"

# Don't re-poll the account for a cross-device acceptance more than once per this
# interval — the local record covers the common case, so this only paces the
# "did I accept on another machine?" lookup for a not-yet-accepted install.
_SERVER_RECHECK_TTL_S = 300.0

_REQUEST_TIMEOUT_S = 5.0

# When the account could not be reached, remember it for this long and
# answer from the memory instead of paying the network timeout again on the
# next gated command or tool call (an offline machine runs many of both).
# Kept on disk beside the other stamps so every Kiln process on the machine
# shares the one memory, unlike auth_session's process-local hint.
_SETTINGS_KEY_SERVER_UNREACHABLE = "terms_server_unreachable_at"
_SERVER_UNREACHABLE_BACKOFF_S = 60.0


class TermsCheckUnreachable(Exception):
    """The account could not be asked whether it agreed: no answer came back.

    Silence, as against an answer.  A server that answers "no" (any HTTP
    error) has judged the bearer, and the gate shows the Terms; a network
    that never delivers the question has judged nothing.  For an install
    that holds an account identity, :func:`is_current` raises this instead
    of answering ``False``, and the gates run the command (the repo's own
    line: infrastructure errors fail open; only a person shown the Terms who
    declines blocks); otherwise a signed-in install with no network would be
    shown the full Terms for every command.  Never raised for a no-account
    install, which the local record alone gates.
    """


#: What follows "run kiln signin" on a machine whose sign-in lapsed, with the
#: one slot each door fills in its own way: the CLI asks "here afterwards",
#: the MCP gate "with a one-tap link".  Shared so the two doors cannot drift.
LAPSED_SIGNIN_FOLLOWUP = (
    "If your account has already agreed to Kiln's Terms of Use, that is all it "
    "takes; if not, you'll be asked {where}."
)


def _hosted_api_base() -> str:
    """The hosted API base — ``KILN_API_URL`` override else the default.

    Mirrors ``server._pro_api_call`` (lazily imported so this low-level module
    never drags in the heavy server module at import time).
    """
    override = (os.environ.get("KILN_API_URL") or "").strip()
    if override:
        return override.rstrip("/")
    try:
        from kiln.server import _HOSTED_KILN_API_URL

        return _HOSTED_KILN_API_URL.rstrip("/")
    except Exception:
        return "https://api.kiln3d.com"


def _account_bearer() -> str:
    """The install's hosted-API bearer: the paired sign-in token.

    Same source as ``server._pro_api_call``.  Empty string when this is a
    no-account install — the local record is then the only gate, by design.
    """
    try:
        from kiln.server import _paired_access_token

        return _paired_access_token() or ""
    except Exception:
        return ""


def _is_safe_base(base: str) -> bool:
    """Only put the bearer on the wire over https (localhost exempt for dev)."""
    return (
        base.startswith("https://")
        or base.startswith("http://127.0.0.1")
        or base.startswith("http://localhost")
    )


def _server_request(path: str, method: str, bearer: str, payload: dict | None = None):
    """Call a hosted terms endpoint: the decoded answer, ``None`` when the
    server answered with a refusal or something unreadable, and
    :class:`TermsCheckUnreachable` when no answer came back at all (offline,
    DNS, a timeout).  The distinction is the whole point: a refusal is a
    judgment on this bearer, silence is not.

    Stdlib-only (urllib) so terms.py — imported early in CLI startup — never
    forces an httpx dependency on the free tier.
    """
    base = _hosted_api_base()
    if not _is_safe_base(base):
        return None
    import json
    import urllib.error  # noqa: F401  (urlopen raises urllib.error subclasses)
    import urllib.request

    from kiln.api_device import device_fingerprint_headers
    from kiln.web_trust import urlopen

    try:
        headers = client_headers({"Authorization": f"Bearer {bearer}"})
        # The /api/terms/* routes are gated by _require_authed_tenant; the
        # device fingerprint names this machine to them.
        headers.update(device_fingerprint_headers())
        data = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(payload).encode()
        req = urllib.request.Request(
            f"{base}{path}", data=data, headers=headers, method=method
        )
        with urlopen(req, timeout=_REQUEST_TIMEOUT_S) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError:
        # The server answered, and the answer was no.
        return None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        # Nothing answered: the question never arrived or the answer never came.
        raise TermsCheckUnreachable(_plain_words.sentence(exc)) from exc
    except Exception:
        # An answer we could not read — the local record is the fallback.
        return None


def get_accepted_version(*, db=None) -> str | None:
    """Return the accepted terms version, or ``None`` if never accepted."""
    if db is None:
        from kiln.persistence import get_db

        db = get_db()
    return db.get_setting(_SETTINGS_KEY_VERSION)


def get_accepted_at(*, db=None) -> float | None:
    """Epoch seconds when the current terms were accepted, or ``None``."""
    if db is None:
        from kiln.persistence import get_db

        db = get_db()
    raw = db.get_setting(_SETTINGS_KEY_TIMESTAMP)
    try:
        return float(raw) if raw else None
    except (TypeError, ValueError):
        return None


def review(*, db=None) -> None:
    """Print the terms summary and this install's current acceptance status.

    Powers ``kiln accept-terms`` when the user has ALREADY accepted, so the
    command lets them re-read exactly what they agreed to — and see when —
    instead of a bare "already accepted" line they can't inspect.
    """
    import datetime as _dt

    import click

    click.echo()
    click.echo(click.style("  Terms of Use", bold=True))
    click.echo(click.style("  ------------", bold=True))
    click.echo(_TERMS_SUMMARY)
    click.echo()
    if get_accepted_version(db=db) == _CURRENT_TERMS_VERSION:
        at = get_accepted_at(db=db)
        when = _dt.datetime.fromtimestamp(at).strftime("%Y-%m-%d") if at else "previously"
        click.echo(click.style(
            f"  ✓ You accepted these terms (v{_CURRENT_TERMS_VERSION}) on {when}.",
            fg="green",
        ))
    else:
        click.echo(click.style(
            "  You have not accepted the current terms yet — run "
            f"`{kiln_command('accept-terms')}` to review and accept.",
            fg="yellow",
        ))
    click.echo()


def is_current(*, db=None, force_server: bool = False) -> bool:
    """Return ``True`` if the user has accepted the current terms version.

    Account-aware: the local record is authoritative (fast, offline-safe).  When
    it is stale AND this install has an account bearer, the server is consulted
    at most once per :data:`_SERVER_RECHECK_TTL_S` to import an acceptance made
    on another device, backfilling the local record on success.  No bearer ->
    local-only (the no-account floor).  ``force_server`` bypasses that throttle —
    the MCP gate sets it right after minting an accept link, so the user's tap is
    seen on the very next call instead of waiting out the recheck window.

    Raises :class:`TermsCheckUnreachable` when the account could not be asked
    at all AND the token file holds an account identity (a session the install
    would hand out or renew): the gates then run the command rather than show
    the Terms to someone whose account may well have agreed.  A no-account
    install, and one whose session the server refused for good (which never
    reaches the server: no bearer), answer ``False`` as before.
    """
    if db is None:
        from kiln.persistence import get_db

        db = get_db()

    if get_accepted_version(db=db) == _CURRENT_TERMS_VERSION:
        return True

    bearer = _account_bearer()
    if not bearer:
        return False

    # Throttle the cross-device lookup so a not-yet-accepted install doesn't poll
    # on every gated call.
    # Throttle bookkeeping is best-effort: a settings-DB hiccup (e.g. a transient
    # write-lock) must NOT abort the acceptance check — that would fail the gate
    # OPEN over benign infra — so both the read and the write are guarded.
    now = time.time()
    if not force_server:
        try:
            last = float(db.get_setting(_SETTINGS_KEY_SERVER_CHECK) or 0)
        except Exception:
            last = 0.0
        # Throttle only when the last check is in the recent PAST.  A future-dated
        # stamp (system clock rolled back — NTP correction, VM snapshot, manual
        # set) would make (now - last) negative and otherwise lock out the cross-
        # device import until real time caught back up; the lower bound stops that.
        if 0 <= now - last < _SERVER_RECHECK_TTL_S:
            return False
        # The account was unreachable a moment ago: answer as it did then,
        # without another network timeout.  Same lower bound as above
        # against a clock rolled back.
        try:
            unreachable_at = float(db.get_setting(_SETTINGS_KEY_SERVER_UNREACHABLE) or 0)
        except Exception:
            unreachable_at = 0.0
        if 0 <= now - unreachable_at < _SERVER_UNREACHABLE_BACKOFF_S:
            if _account_identity_on_disk():
                raise TermsCheckUnreachable("the account was unreachable a moment ago")
            return False

    try:
        resp = _server_request("/api/terms/acceptance", "GET", bearer)
    except TermsCheckUnreachable:
        # No recheck stamp on silence: once the memory below lapses, the
        # next command asks again instead of waiting out the recheck window
        # on an answer that never came.
        with contextlib.suppress(Exception):
            db.set_setting(_SETTINGS_KEY_SERVER_UNREACHABLE, str(now))
        if _account_identity_on_disk():
            raise
        return False
    # Stamped only after an answer.  Couldn't stamp — fine, we re-poll next time.
    with contextlib.suppress(Exception):
        db.set_setting(_SETTINGS_KEY_SERVER_CHECK, str(now))

    if (
        isinstance(resp, dict)
        and resp.get("accepted")
        and resp.get("version") == _CURRENT_TERMS_VERSION
    ):
        # Accepted on another device — backfill local so future checks are fast
        # and offline-safe (the server already has it, so don't re-POST).  This
        # install did not see HOW they agreed, so it keeps no method: a stale
        # one from an earlier version must never be replayed as this one's.
        db.set_setting(_SETTINGS_KEY_VERSION, _CURRENT_TERMS_VERSION)
        db.set_setting(_SETTINGS_KEY_TIMESTAMP, str(now))
        db.set_setting(_SETTINGS_KEY_METHOD, "")
        db.set_setting(_SETTINGS_KEY_VERBATIM, "")
        return True
    return False


def _account_identity_on_disk() -> bool:
    """Whether the token file holds a session this install would hand out or
    renew (:func:`kiln.auth_session.stored_session_state` says ``stored``).
    Read from the file alone, never the network; ``False`` on any trouble, so
    an unreadable file is treated as no account."""
    try:
        from kiln.auth_session import stored_session_state

        return stored_session_state() == "stored"
    except Exception:
        return False


def lapsed_account_signin() -> str:
    """Why a stale local record could not be checked against the account, or
    ``""`` when there is nothing in the way.

    Non-empty on a machine that holds a signed-in account -- an email in the
    token file -- whose session the server has refused for good, so
    :func:`is_current` had no bearer and fell back to the local record.  That
    record alone cannot say "never accepted": the account may well have agreed
    to this version on another device.  A gate that sees this sentence should
    repeat it and point at ``kiln signin`` instead of showing the Terms; the
    sign-in brings the account's agreement onto the machine
    (``auth_commands._complete_signin``).

    Read from the token file alone, in the words every other door uses for a
    lapsed sign-in (:func:`kiln.auth_session.lapsed_signin_message`).  Empty
    on a machine that was never signed in, and while the session can still
    renew itself, so it never raises and never touches the network.
    """
    try:
        from kiln.auth_session import lapsed_signin_message

        return lapsed_signin_message()
    except Exception:
        return ""


def _agreement_payload(db) -> dict:
    """The account-side record of this install's agreement: how the person
    agreed (``unknown`` for an agreement recorded before the method was kept),
    their exact words where they typed some, and the version they agreed to —
    which the server holds the record to."""
    return {
        "method": db.get_setting(_SETTINGS_KEY_METHOD) or "unknown",
        "verbatim_text": db.get_setting(_SETTINGS_KEY_VERBATIM) or None,
        "version": _CURRENT_TERMS_VERSION,
    }


def record_acceptance(*, db=None, method: str = "setup", verbatim_text: str | None = None) -> None:
    """Record acceptance of the current terms version.

    Always writes the local record (the floor for every install).  When an
    account bearer is present, ALSO best-effort mirrors the acceptance to the
    account so it is honored on the user's other devices and surfaces.  ``method``
    names the surface (``setup`` / ``cli`` / ``cli_noninteractive`` / ``env`` /
    ``mcp_in_chat`` / ``web_checkbox``); ``verbatim_text`` carries the exact
    phrase a user typed for the in-chat MCP path (the consent proof there).
    """
    if db is None:
        from kiln.persistence import get_db

        db = get_db()
    db.set_setting(_SETTINGS_KEY_VERSION, _CURRENT_TERMS_VERSION)
    db.set_setting(_SETTINGS_KEY_TIMESTAMP, str(time.time()))
    db.set_setting(_SETTINGS_KEY_METHOD, method)
    db.set_setting(_SETTINGS_KEY_VERBATIM, verbatim_text or "")

    bearer = _account_bearer()
    if bearer:
        with contextlib.suppress(TermsCheckUnreachable):
            _server_request("/api/terms/accept", "POST", bearer, _agreement_payload(db))


def sync_to_account(
    *, db=None, bearer: str | None = None, version: str | None = None
) -> bool:
    """Hand the account this install's agreement to the current terms.

    :func:`record_acceptance` mirrors an agreement to the account only when the
    install has a bearer at that moment, so agreeing first and signing in second
    left the account without it — and the hosted API refuses work until the
    ACCOUNT has agreed.  This sends the agreement this install already holds,
    with how the person made it.  Called when a sign-in completes and when the
    hosted API refuses a call for want of an agreement.

    Never agrees for anyone: without a local agreement to the current version it
    sends nothing.  ``version`` is the version the server asked for, from its
    refusal; any other version sends nothing, because agreeing to one version is
    not agreeing to another.  ``bearer`` defaults to this install's.  Returns
    ``True`` only when the server confirmed it holds the agreement.
    """
    if db is None:
        from kiln.persistence import get_db

        db = get_db()
    if get_accepted_version(db=db) != _CURRENT_TERMS_VERSION:
        return False
    if version is not None and version != _CURRENT_TERMS_VERSION:
        return False
    token = _account_bearer() if bearer is None else bearer
    if not token:
        return False
    try:
        resp = _server_request("/api/terms/accept", "POST", token, _agreement_payload(db))
    except TermsCheckUnreachable:
        return False
    return (
        isinstance(resp, dict)
        and resp.get("accepted") is True
        and resp.get("version") == _CURRENT_TERMS_VERSION
    )


_ACCEPT_PHRASE = "I accept"


def prompt_acceptance(method: str = "setup") -> bool:
    """Display the terms summary and take EXPLICIT typed consent.

    Returns ``True`` only when the user types the acceptance phrase
    (case-insensitive, whitespace-forgiving) — never a default keypress, so
    consent is a deliberate act rather than a reflexive Enter.  The verbatim
    text is recorded as the consent proof, the same as the in-chat MCP path.
    ``method`` names the surface that prompted (``setup`` / ``cli`` / ...) and is
    recorded with the acceptance.
    """
    import click

    click.echo()
    click.echo(click.style("  Terms of Use", bold=True))
    click.echo(click.style("  ------------", bold=True))
    click.echo(_TERMS_SUMMARY)
    click.echo()
    click.echo(
        "  To accept, type "
        + click.style(_ACCEPT_PHRASE, bold=True)
        + " and press Enter (anything else cancels):"
    )
    try:
        typed = click.prompt("  >", prompt_suffix=" ", default="", show_default=False)
    except (click.Abort, EOFError):
        click.echo()
        return False
    if " ".join(typed.split()).rstrip(".").casefold() != _ACCEPT_PHRASE.casefold():
        click.echo(click.style("  Terms not accepted.", fg="yellow"))
        click.echo()
        return False
    record_acceptance(method=method, verbatim_text=typed.strip())
    click.echo(click.style("  Terms accepted. Thank you.", fg="green"))
    click.echo()
    return True
