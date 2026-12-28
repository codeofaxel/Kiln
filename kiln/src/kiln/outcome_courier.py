"""Carries how each print ended to the person's Kiln account.

Every print Kiln starts is one row on this computer (``print_outcomes`` in
``kiln.persistence``): which version, which machine, which nozzle, how it
ended and who said so.  Whose it is is written on it as it starts
(:mod:`kiln.print_accounts`).  When it settles, whatever its ending, its row is
copied to that account and to no other: the workshop's version row can then
show the mark, the start on the account gets its ending, and they can answer
"did it come out?" from a phone.  An ending nobody could name goes up as
``unknown``, never as a success.  The account keeps the same rule this computer
does: a weaker source never changes an ending a stronger one settled.

What goes up for every print, and all that goes up for a print of no kept
version: the row's own account id (random, minted here once; never the job
id, which is often a file's name), the id of the start record Kiln's servers
made for the print, when they made one (theirs, handed to this computer at
the start), and, when it names that record, the AI app that asked for the
print, as its word in :data:`kiln.agent_host.APPS`
(:mod:`kiln.print_asked_from`; left out when no app did), the ending, who
settled it, a failure-vocabulary word, whether any plastic was laid before
the print ended (yes or no, left out when not known), how far it got (a share
and a layer number), the machine as a one-way code (:func:`kiln.outbound_guard.machine_code`, the same code for the same
machine on this computer, meaningless anywhere else), the printer's model
word, the material word, what was said of the spools it used
(:mod:`kiln.print_filaments`: for each filament the file's plastic, and the
plastic, color, maker and product name as the printer or a spool tracker
beside it reports them, as the person told Kiln, and as they said afterwards),
and the start and end times.  What it was made in comes back in the answer.

For a print of a kept version, also: the version, design and branch ids, the
nozzle size, a note the person or their agent wrote on how it came out,
labelled with who wrote it (:mod:`kiln.outcome_note`), sent only when it
changed here (a note deleted here goes up as a delete), and what the row
holds of :mod:`kiln.print_evidence`: a one-way code of the settings the file
was sliced with, the spool as a one-way code
(:func:`kiln.outbound_guard.spool_code`) and the firmware version, only when
it is a bare version (:func:`kiln.outbound_guard.version_text`); when the
owner said to print an abrasive filament through a nozzle that is not
wear-resistant, that word: the filaments' type words and each nozzle's
position and material (:func:`kiln.print_lineage.soft_nozzle_of`); for a print
that was an experiment (:mod:`kiln.experimental_print`), the word for which one
and the nozzle sizes it used; and how much plastic it used
(:func:`kiln.material_used.fields_of`: the grams, where the figure came from
in one word, the filament's type words and grams per extruder).

No printer name, serial, address, file name, settings, spool id or the number
on a spool's tag; a system string in ``notes`` with no label (a hook's
"auto-recorded ...") stays here.

Not sent: a print that is not the signed-in account's own, and one that is
nobody's (:mod:`kiln.print_accounts`); a print still ``pending``; one kept on
this computer only (:mod:`kiln.print_keeping`); one of a design that is locked
to it now, and, while any design is, one whose own design could not be read
(:func:`locked_here`), until it can be; anything at all when nobody is signed
in, or when the sign-in changes before a push is sent (:func:`push_owed`); and
anything on Kiln's own servers.  Switched off
with ``KILN_OUTCOME_COURIER=0``; quiet under a test run or a sandbox unless
``KILN_OUTCOME_COURIER_IN_TESTS=1``.

:func:`push_soon` is called by ``KilnDB.save_print_outcome`` after every
settled row, so every door that records an ending is covered without knowing
this module exists.  It never raises and never waits: the push runs on one
background thread, a moment later, so a burst of endings goes up together.

A process that ends before that moment still sends: the gathered push is
flushed as the process exits (:func:`flush`), bounded by
:data:`_EXIT_WAIT_S`, so a short-lived process (a watcher that leaves as
soon as nothing is pending, a terminal command) sends too.
"""

from __future__ import annotations

import atexit
import logging
import os
import re
import threading
import time
from collections.abc import Collection
from typing import Any

logger = logging.getLogger(__name__)

TOOL = "outcome_courier"
#: This module's name in :data:`kiln.outbound_guard.VERSION_FIELDS`.
SENDER = "kiln/outcome_courier.py"
PUSH_PATH = "/api/cloud/outcomes/push"
#: Where a forgotten print is forgotten on the account too.
FORGET_PATH = "/api/cloud/outcomes/forget"
SWITCH_ENV = "KILN_OUTCOME_COURIER"
TEST_OPT_IN_ENV = "KILN_OUTCOME_COURIER_IN_TESTS"
#: The most rows one push carries, matching what the server takes.
MAX_ROWS = 200
#: The most calls one push makes to have prints forgotten; what is left
#: goes with the next.
_FORGET_CALLS = 20
#: How long a burst of endings is gathered before it goes up (seconds).
_GATHER_S = 3.0
#: The longest one push waits on Kiln's servers (seconds).
_WAIT_S = 20.0
#: The longest an exiting process waits for its gathered push (seconds).
_EXIT_WAIT_S = 8.0

#: The key the app that asked for a print goes under: one the outbound guard
#: passes only for a word on Kiln's own list.
APP_KEY = "agent_app"
#: The answer's key, and its word, that say the account keeps that app.
APP_KEPT_KEY, APP_KEPT = "asking_app", "kept"
#: The setting that says which prints sent before the account kept the app have
#: been owed to it again: those :func:`asking_app` names an app for.
APPS_OWED_SETTING, APPS_OWED = "outcome_apps_owed", "recorded starts"

_SYNC_ID = re.compile(r"^[0-9a-f]{32}$")
_WORD = re.compile(r"^[a-z_]{1,40}$")
_SETTINGS_CODE = re.compile(r"^[0-9a-f]{16,64}$")

_lock = threading.Lock()
_timer: threading.Timer | None = None
#: Set while a push is on the wire, so an exit waits for it rather than
#: sending the same rows a second time.
_pushing = threading.Event()
#: Set when a row was offered while a push was on the wire: that push may
#: have read its rows already, so one more follows it.
_offered_while_pushing = False
_exit_hook_set = False


def _enabled() -> bool:
    if os.environ.get(SWITCH_ENV, "").strip() == "0":
        return False
    try:
        from kiln.runtime_env import is_hosted_multitenant

        if is_hosted_multitenant():
            return False
    except Exception:  # noqa: BLE001 -- an unknown posture sends nothing
        return False
    try:
        from kiln.dev_home_guard import SANDBOX_ENV, _pytest_running

        if (_pytest_running() or os.environ.get(SANDBOX_ENV, "").strip()) and not os.environ.get(
            TEST_OPT_IN_ENV, ""
        ).strip():
            return False
    except Exception:  # noqa: BLE001
        return False
    return True


def push_soon() -> None:
    """Send the owed rows a moment from now, on one background thread."""
    global _timer, _offered_while_pushing
    if not _enabled():
        return
    global _exit_hook_set
    with _lock:
        if not _exit_hook_set:
            atexit.register(flush)
            _exit_hook_set = True
        if _timer is not None and _timer.is_alive():
            if _pushing.is_set():
                _offered_while_pushing = True
            return
        _timer = threading.Timer(_GATHER_S, _push_quietly)
        _timer.daemon = True
        _timer.start()


def push_now(wait: float = _WAIT_S) -> dict[str, Any]:
    """:func:`push_owed`, on this thread, for a caller the person waits on.
    Never raises."""
    if not _enabled():
        return {"sent": 0, "why": "switched_off"}
    try:
        return push_owed(wait=wait)
    except Exception:  # noqa: BLE001 -- the next push carries it
        logger.debug("outcome courier push failed", exc_info=True)
        return {"sent": 0, "why": "not_taken"}


def _push_quietly(wait: float = _WAIT_S) -> None:
    global _timer, _offered_while_pushing
    _pushing.set()
    try:
        # A forgotten print is forgotten on the account whatever the
        # account's choice: forgetting is always the person's to ask.
        forget_owed(wait=wait)
        push_owed(wait=wait)
    except Exception:  # noqa: BLE001 -- the next ending tries again
        logger.debug("outcome courier push failed", exc_info=True)
    finally:
        _pushing.clear()
        with _lock:
            _timer = None
            again, _offered_while_pushing = _offered_while_pushing, False
        if again:
            push_soon()


def flush(wait: float = _EXIT_WAIT_S) -> bool:
    """Send a push that is still being gathered, now, on this thread.

    Called as the process exits, and by a caller about to leave.  A push
    already on the wire is waited for, up to *wait* seconds, and not sent
    again; with nothing gathered this does nothing.  Returns whether a
    gathered push was sent or waited for.  Never raises.
    """
    global _timer
    try:
        with _lock:
            timer = _timer
        if timer is None or not timer.is_alive():
            return False
        if _pushing.is_set():
            timer.join(wait)
            # A row offered during that push is gathered again: send it too.
            with _lock:
                follow_up = _timer
            if follow_up is not None and follow_up is not timer and follow_up.is_alive():
                flush(wait)
            return True
        timer.cancel()
        with _lock:
            if _timer is timer:
                _timer = None
        if not _enabled():
            return False
        _push_quietly(wait)
        return True
    except Exception:  # noqa: BLE001 -- an exit never fails on a push
        logger.debug("outcome courier flush failed", exc_info=True)
        return False


def asking_app(row: dict[str, Any]) -> str:
    """The AI app that asked for the print *row*, as its account hears it:
    named only for a print whose start Kiln's servers recorded, which is what
    the Privacy Policy says is kept.  ``""`` for any other print, and for one
    no app asked for."""
    from kiln.print_asked_from import app_of
    from kiln.print_consent import as_start_event_id

    return app_of(row.get("asked_from")) if as_start_event_id(row.get("start_event_id")) else ""


def _owe_earlier_apps(db: Any, just_sent: Collection[int]) -> None:
    """The account keeps which app asked for a print: once on this computer,
    owe it the prints it took before it did, less the ones in *just_sent*, so
    each goes up again with its app.  Never raises."""
    try:
        if db.get_setting(APPS_OWED_SETTING) == APPS_OWED:
            return
        db.owe_to_account_again(
            [row for row in db.prints_an_app_asked_for() if row["id"] not in just_sent and asking_app(row)],
            because="app",
        )
        db.set_setting(APPS_OWED_SETTING, APPS_OWED)
    except Exception:  # noqa: BLE001 -- the endings are kept either way
        logger.debug("prints sent before their app was kept were not owed again", exc_info=True)


def account_row(row: dict[str, Any], sync_id: str) -> dict[str, Any]:
    """*row* as it goes to the account: the named fields, nothing else.  A
    print of no kept version sends its ending and what was said of its spools."""
    from kiln import print_filaments
    from kiln.outbound_guard import machine_code, spool_code
    from kiln.outcome_note import NOTE_BY, clean_note
    from kiln.print_consent import as_start_event_id
    from kiln.print_evidence import wire_firmware

    out: dict[str, Any] = {"source_job_id": sync_id, "ending": row.get("outcome")}
    # The start this ending ends, when Kiln's servers recorded one.
    event_id = as_start_event_id(row.get("start_event_id"))
    if event_id:
        out["print_event_id"] = event_id
    app = asking_app(row)
    if app:
        out[APP_KEY] = app
    reached = row.get("reached_plastic")
    if reached in (0, 1):
        out["reached_plastic"] = bool(reached)
    for key, src in (("printer_model", "printer_model"), ("determined_by", "determined_by"), ("material", "material_type")):
        value = row.get(src)
        if isinstance(value, str) and value.strip():
            out[key] = value.strip()
    code = machine_code(row.get("machine_fingerprint")) if row.get("machine_fingerprint") else None
    if code:
        out["machine_code"] = code
    failure = row.get("failure_mode")
    if isinstance(failure, str) and _WORD.match(failure):
        out["failure_mode"] = failure
    share = row.get("progress_at_end")
    if isinstance(share, (int, float)) and not isinstance(share, bool) and 0.0 <= share <= 1.0:
        out["progress_at_end"] = float(share)
    layer = row.get("layer_at_end")
    if isinstance(layer, int) and not isinstance(layer, bool) and layer >= 0:
        out["layer_at_end"] = layer
    for key, src in (("started_at", "created_at"), ("ended_at", "ended_at")):
        when = row.get(src)
        if isinstance(when, (int, float)) and not isinstance(when, bool) and when > 0:
            out[key] = float(when)
    out.update(print_filaments.fields_of(row))
    if not row.get("version_id"):
        return out

    out["version_id"] = row["version_id"]
    for key in ("design_id", "branch_id"):
        value = row.get(key)
        if isinstance(value, str) and value.strip():
            out[key] = value.strip()
    nozzle = row.get("nozzle_diameter_mm")
    if isinstance(nozzle, (int, float)) and not isinstance(nozzle, bool) and nozzle > 0:
        out["nozzle_diameter_mm"] = float(nozzle)
    if row.get("stop_reason_asked"):
        from kiln.failure_vocabulary import ending_wants_a_question

        # The person was asked about this ending and had nothing to add.
        if ending_wants_a_question(row.get("outcome"), row.get("failure_mode"), row.get("determined_by")):
            out["person_said_unchecked"] = True
    note_by = row.get("note_by")
    if note_by in NOTE_BY:
        note = clean_note(row.get("notes"))
        if note:
            out["note"] = note
            out["note_by"] = note_by
    settings = row.get("settings_code")
    if isinstance(settings, str) and _SETTINGS_CODE.fullmatch(settings):
        out["settings_code"] = settings
    spool = spool_code(row.get("spool_id")) if isinstance(row.get("spool_id"), str) else None
    if spool:
        out["spool_code"] = spool
    firmware = wire_firmware(row.get("firmware_version"))
    if firmware:
        out["firmware"] = firmware
    soft = _soft_nozzle_word(row.get("lineage_id"))
    if soft:
        out["soft_nozzle"] = soft
    from kiln.experimental_print import read_recorded

    experiment = read_recorded(row.get("experiment"))
    if experiment:
        out["experiment"], out["nozzle_sizes"] = experiment[0], list(experiment[1])
    from kiln.material_used import fields_of

    out.update(fields_of(row))
    return out


_RUN_WORD = re.compile(r"^[A-Za-z0-9 +._-]{1,40}$")
_NOZZLE_WORD = re.compile(r"^[a-z_]{1,40}$")


def _soft_nozzle_word(lineage_id: Any) -> dict[str, Any] | None:
    """The owner's word to print an abrasive filament through a nozzle that
    is not wear-resistant, as the account keeps it: ``{"confirmed_by":
    "owner", "filaments": [type words], "nozzles": [{"position", "material"}]}``,
    each in its own shape, or ``None``."""
    from kiln.print_lineage import soft_nozzle_of

    kept = soft_nozzle_of(lineage_id if isinstance(lineage_id, str) else None)
    if not kept or kept.get("confirmed_by") != "owner":
        return None
    words = [
        str(f.get("material") or "").strip() for f in kept.get("filaments") or () if isinstance(f, dict)
    ]
    words = list(dict.fromkeys(w for w in words if _RUN_WORD.match(w)))[:5]
    nozzles = []
    for n in kept.get("nozzles") or ():
        if not isinstance(n, dict):
            continue
        position = n.get("position")
        material = str(n.get("material") or "").strip().lower()
        if position is not None and (isinstance(position, bool) or not isinstance(position, int) or not 1 <= position <= 16):
            continue
        if not _NOZZLE_WORD.match(material):
            continue
        nozzles.append({"position": position, "material": material})
    if not words or not nozzles:
        return None
    return {"confirmed_by": "owner", "filaments": words, "nozzles": nozzles[:16]}


def _note_part(state: str | None) -> str:
    """The note half of a pushed state (``outcome|by|note_by|text``); empty
    for a state with no labelled note."""
    parts = (state or "").split("|", 2)
    return parts[2] if len(parts) == 3 else ""


def note_change(row_out: dict[str, Any], pushed_state: str | None, state: str) -> dict[str, Any]:
    """*row_out* with its note as the account should take it: sent only when
    the note changed on this computer since the account last took the row,
    and a note deleted here sent as a delete.  An unchanged note is left out,
    so a later ending never sends this computer's stale copy over a note the
    person changed or deleted on the web.  A print of no kept version carries
    no note, so it has none to take back."""
    before, now = _note_part(pushed_state), _note_part(state)
    out = dict(row_out)
    if "version_id" not in out:
        return out
    if before == now:
        out.pop("note", None)
        out.pop("note_by", None)
    elif not now:
        out.pop("note", None)
        out["note_clear"] = True
        out["note_by"] = "person"
    return out


def _rows_that_may_go(db: Any, account: str, limit: int) -> tuple[list[dict[str, Any]], int]:
    """Up to *limit* rows to send *account* now, and how many were passed over
    because they stay here (:func:`_kept_here`): those hold back no other."""
    going: list[dict[str, Any]] = []
    staying: set[int] = set()
    while len(going) < limit:
        rows = db.outcomes_owed_to_account(
            limit=limit, account=account, leaving_out=[*staying, *(row["id"] for row in going)],
        )
        here = _kept_here(rows) if rows else set()
        staying |= here
        going += [row for row in rows if row["id"] not in here]
        if len(rows) < limit:
            break
    return going[:limit], len(staying)


#: What of a row says which design it is of (:func:`locked_here`).
_SAYS_ITS_DESIGN = ("design_id", "version_id", "branch_id", "lineage_id", "file_name")


def _kept_here(rows: list[dict[str, Any]]) -> set[int]:
    """The ids of *rows* that stay on this computer: a print of a design
    locked to it, and one whose design could not be read, which is asked again
    at the next push (:func:`locked_here`).  With the locks themselves unread,
    every row."""
    import sqlite3

    from kiln.history_vault import HistoryVault, _kiln_home

    if not (_kiln_home() / "history_vault.db").is_file():
        return set()
    try:
        vault = HistoryVault()
    except sqlite3.Error:
        logger.warning("outcome courier: this computer's records could not be read; nothing was sent")
        return {r["id"] for r in rows}
    judged: dict[tuple[Any, ...], bool | None] = {}
    here: set[int] = set()
    try:
        for row in rows:
            which = tuple(row.get(key) for key in _SAYS_ITS_DESIGN)
            if which not in judged:
                judged[which] = locked_here(row, vault)
                if judged[which] is None:
                    logger.warning("outcome courier: the design of a print could not be read; its ending stays here for now")
            if judged[which] is not False:
                here.add(row["id"])
    finally:
        vault.close()
    return here


def locked_here(row: dict[str, Any], vault: Any = None) -> bool | None:
    """Whether the print *row* is of a design locked to this computer.

    ``None`` when that could not be read, which is never ``False``: a print
    that may be of a locked design is treated as one until it is known not to
    be.  With nothing locked here, nothing is in doubt.

    A row's design is every design it names: its own ``design_id``, and the
    ones this computer's records say its version and branch belong to.  A row
    that names none is judged by every design behind the slices it may be of
    (:func:`kiln.print_lineage.models_behind`).  Never raises.
    """
    from kiln import held_versions, print_lineage, unread_records
    from kiln.history_vault import HistoryVault, _kiln_home

    own = None
    try:
        if vault is None:
            if not (_kiln_home() / "history_vault.db").is_file():
                return False
            own = vault = HistoryVault()
        if not vault.locked_designs():
            return False
        with unread_records.noticed() as unread:
            designs = {row.get("design_id")}
            if row.get("version_id"):
                # A version the history never took in is looked for everywhere
                # else a design is kept.
                designs.add(
                    vault.design_of_version(row["version_id"]) or held_versions.design_of(row["version_id"])
                )
            if row.get("branch_id"):
                designs.add(vault.design_of_branch(row["branch_id"]))
            designs.discard(None)
            if not designs:
                for hashes in print_lineage.models_behind(row.get("lineage_id"), row.get("file_name")):
                    designs |= held_versions.designs_behind(hashes)
        if any(vault.is_locked(design_id) for design_id in designs):
            return True
        # A record of another design that cannot be read says nothing of a
        # locked one.
        return None if any(not of or vault.is_locked(of) for _what, of in unread) else False
    except Exception:  # noqa: BLE001 -- not read is not known to be free to send
        logger.debug("design of a print not read", exc_info=True)
        return None
    finally:
        if own is not None:
            own.close()


def forget_owed(*, db: Any = None, wait: float = _WAIT_S) -> dict[str, Any]:
    """Ask the account signed in here to forget the prints of its own that
    were forgotten on this computer, by their account ids (random, minted
    here), and every print of a design it was asked to forget.

    What another account owes waits until it signs in here again.  A print
    whose account is not on record is asked of each account that signs in
    here, once: its id says nothing to one that does not have it.  Owed until
    the account has answered, and nothing is asked once the sign-in changes.
    *wait* is the longest all of it waits on Kiln's servers; never raises for
    the network."""
    from kiln.auth_session import account_code_of, account_code_on_file, resolve_api_bearer
    from kiln.history_courier import _request

    bearer = resolve_api_bearer()
    if not bearer.token:
        return {"asked": 0, "why": "signed_out"}
    account = account_code_of(bearer.token)
    if db is None:
        from kiln.persistence import get_db

        db = get_db()
    asked, until = 0, time.monotonic() + wait
    for _call in range(_FORGET_CALLS):
        if (left := until - time.monotonic()) <= 0:
            return {"asked": asked, "why": "out_of_time"}
        owed = db.forget_owed(account, limit=MAX_ROWS)
        if not owed["ids"] and not owed["designs"]:
            break
        if account_code_on_file() != account:
            return {"asked": asked, "why": "sign_in_changed"}
        answer = _request(TOOL, "POST", FORGET_PATH, {"ids": list(owed["ids"]), "design_ids": list(owed["designs"])},
                          timeout=left, bearer=bearer)
        if answer.get("success") is False or answer.get("status") == "error":
            return {"asked": asked, "why": "not_taken", "code": answer.get("code")}
        db.forget_taken(account, owed["ids"], owed["designs"])
        asked += len(owed["ids"]) + len(owed["designs"])
    return {"asked": asked} if asked else {"asked": 0, "why": "nothing_owed"}


def push_owed(*, db: Any = None, limit: int = MAX_ROWS, wait: float = _WAIT_S) -> dict[str, Any]:
    """Send every settled row the account has not taken yet.  Returns what
    happened, in words a caller can show; never raises for the network.
    *wait* is the longest the push waits on Kiln's servers.

    One sign-in for all of it: where its prints are kept, which rows are its
    own and the send.  When this computer is no longer signed in to that
    account by the time they would go, nothing is sent and every row stays
    owed."""
    from kiln.auth_session import account_code_of, account_code_on_file, resolve_api_bearer

    bearer = resolve_api_bearer()
    if not bearer.token:
        return {"sent": 0, "why": "signed_out"}
    account = account_code_of(bearer.token)
    from kiln import print_keeping

    # This computer only: nothing goes up, and an unread choice sends nothing
    # until it is read (kiln.print_keeping).
    choice = print_keeping.refresh_account_choice(bearer=bearer)
    if choice != print_keeping.ACCOUNT:
        return {"sent": 0, "why": "kept_on_this_computer" if choice else "choice_unread"}
    if db is None:
        from kiln.persistence import get_db

        db = get_db()
    # The ones that stay here are not marked as sent: unlocking the design
    # later lets them go up, and records that could not be read now may be
    # readable on the next ending.
    sendable, kept_here = _rows_that_may_go(db, account, limit)
    if not sendable and kept_here:
        return {"sent": 0, "why": "locked_to_this_computer", "kept_here": kept_here}
    if not sendable:
        return {"sent": 0, "why": "nothing_owed"}

    from kiln.history_courier import _request
    from kiln.outbound_guard import VERSION_FIELDS, scrub

    if account_code_on_file() != account:
        return {"sent": 0, "why": "sign_in_changed", "owed": len(sendable)}
    # From here on the rows say that they go to this account.  One that was
    # forgotten since it was picked is not among them, and does not go.
    going = db.going_to_account([row["id"] for row in sendable], account)
    payload: list[dict[str, Any]] = []
    states: list[tuple[int, str, str, str]] = []
    went_up: dict[str, tuple[int, float]] = {}
    for row in sendable:
        sync_id = going.get(row["id"], "")
        if not _SYNC_ID.match(sync_id):
            continue
        state = db.account_push_state(row)
        payload.append(note_change(account_row(row, sync_id), row.get("account_pushed_state"), state))
        states.append((row["id"], state, row.get("failure_mode") or "", row.get("account_pushed_state") or ""))
        words = (row.get("spools_said") or {}).get("corrected") or [{"at": 0.0}]
        went_up[sync_id] = (row["id"], words[-1]["at"])
    if not payload:
        return {"sent": 0, "why": "nothing_owed"}
    from kiln import after_print_question, print_filaments

    # The body also says this computer can show the question a print that
    # came out owes the person; the account's answer carries one when it
    # does (kiln.after_print_question).
    body = {"rows": scrub(payload, version_keys=VERSION_FIELDS[SENDER]), after_print_question.REQUEST_KEY: True}
    try:
        answer = _request(TOOL, "POST", PUSH_PATH, body, timeout=wait, bearer=bearer)
    finally:
        # One forgotten on its way is owed a delete again, whatever came of
        # the send: the account may have been asked before it had it.
        db.owe_deletes_of_the_gone(going, account)
    if answer.get("success") is False or answer.get("status") == "error":
        return {
            "sent": 0, "why": "not_taken", "code": answer.get("code"), "cause": answer.get("why"), "owed": len(payload),
        }
    # Taken, held (a surer answer is already there) and, for a row that names
    # a version or a start, refused (one the account cannot keep) all mean "the
    # account has seen this state".  A row that names neither is a print the
    # account keeps by its own id alone: one it did not name back is a print it
    # does not take yet, and stays owed.
    named_back = {str(sync_id) for word in ("kept", "held") for sync_id in answer.get(word) or ()}
    for (row_id, state, failure_mode, was), row in zip(states, payload, strict=True):
        if row["source_job_id"] in named_back or "version_id" in row or "print_event_id" in row:
            db.mark_pushed_to_account(row_id, state, failure_mode, was)
    if answer.get(APP_KEPT_KEY) == APP_KEPT:
        _owe_earlier_apps(db, {row_id for row_id, *_state in states})
    after_print_question.keep(answer, db=db)
    told = print_filaments.keep(answer, went_up, db=db)
    return {
        "sent": len(payload),
        "kept": len(answer.get("kept") or []),
        "held": len(answer.get("held") or []),
        "refused": int(answer.get("refused") or 0),
        "at": time.time(),
        **({"told": told} if told else {}),
    }
