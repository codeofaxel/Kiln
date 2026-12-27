"""Durable outbox for federated-intelligence contributions.

Community/federation contribution is invisible to the user — opt in once, then
total silence.  Because no human ever sees it, it must never *silently* drop: a
failed send can't rely on someone noticing.  So every contribution is persisted
locally first, then sent; a failed send stays queued and is retried on the next
contribution and on startup.  A per-contribution dedupe key makes the local
enqueue idempotent (no double-queue); the drain commits each row's result as it
lands, so an ill-timed crash replays at most one row.

A print result is one row for one print, and holds the last word on it
(:func:`share_word`): when what this computer knows of a print changes after it
was shared, the same row is sent again with the new word.

Kind-aware: each contribution carries a ``kind`` (``community_print``,
``recovery``, ``nozzle_outcome``, ...).  Senders register per kind via
:func:`register_sender`, and the drain dispatches each row to its kind's
sender — so kiln-pro federation producers reuse this durability without the
outbox importing them (no import cycle, graceful when kiln-pro is absent).  The
built-in ``community_print`` sender (hand it to the Kiln API, which writes
``community_prints``) is registered at import.

The outbox keeps its own SQLite file (``community_outbox.db``, co-located with
``kiln.db``), opened WAL + busy_timeout and routed through
``persistence._retry_on_locked`` — the same write-lock hardening kiln.db uses —
so a contended local write is never lost either.

Concurrency: ``_db_lock`` guards the SQLite connection and is held only for
short local operations — never across a network send.  ``_drain_lock`` ensures
a single drain runs at a time (a second caller returns immediately rather than
re-sending rows the first is mid-flight on).  Together they keep ``enqueue``
from ever blocking behind an in-flight drain's network I/O — the property that
lets print-completion handlers call ``contribute`` without risking a stall.

Maintainer-only observability lives in :func:`status` (never surfaced to the
user); additionally, a row that exhausts its retries logs one WARNING, so a
down federation endpoint shows up in the logs rather than only in a count
nobody reads.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable
from typing import Any

from kiln import plain_words as _plain_words
from kiln.persistence import _retry_on_locked

logger = logging.getLogger(__name__)

# Stop retrying a contribution after this many failed sends.  At that point it
# is "stuck" — surfaced to maintainers via a one-time WARNING and status(),
# never to the user — rather than retried forever (a permanently-bad row
# shouldn't block the queue behind it).
_MAX_ATTEMPTS = 8
_DRAIN_BATCH = 50

# One drain call keeps claiming batches until the queue is empty or it has
# moved this many rows.  A ceiling, not a target: it bounds one startup
# drain's work so a huge backlog can't hold the thread forever, while still
# clearing thousands of rows per run instead of 50.
_DRAIN_MAX_ROWS = 5000

# The outbox is a queue, not an archive.  A delivered row is dead weight the
# moment it ships; a row that exhausted its retries is evidence of an outage,
# so it is kept far longer before being reclaimed.
_DELIVERED_RETENTION_S = 24 * 60 * 60          # 1 day
_DEAD_RETENTION_S = 30 * 24 * 60 * 60          # 30 days
#: How long the row of a print this computer has its own record of is kept
#: once delivered, so a later word about that print can still replace it.
_OWN_PRINT_RETENTION_S = 180 * 24 * 60 * 60    # 180 days
#: How such a print's key begins (:func:`_own_print_key`).
_OWN_PRINT = "print:row:"

#: The default contribution kind — anonymous community print outcomes.
DEFAULT_KIND = "community_print"


class _Deferred:
    """A sender's answer for "the door is busy or shut, not this row".

    Falsy, so a caller that only asks "did it send?" still reads no.  The
    drain asks the sharper question: a deferred row keeps every retry it
    has, and the drain stops, because the next row would meet the same door.
    """

    __slots__ = ()

    def __bool__(self) -> bool:
        return False

    def __repr__(self) -> str:
        return "DEFERRED"


#: Return this from a sender to keep the row queued without spending one of
#: its retries (the server said "later", or could not be reached).
DEFERRED = _Deferred()

_conn: sqlite3.Connection | None = None
# Guards every access to the SQLite connection.  Held only for short local
# operations — NEVER across a network send (see drain()).
_db_lock = threading.Lock()
# Ensures only one drain runs at a time so two drains can't both claim and send
# the same rows.
_drain_lock = threading.Lock()

# Per-kind sender registry.  ``fn(payload, send_id) -> bool``; optional
# ``gate() -> bool`` decides whether opted-in (an opted-out kind enqueues
# nothing).  Registering by kind lets kiln-pro producers reuse this durable
# queue without the outbox importing them — no cycle, graceful if absent.
_SenderEntry = tuple[Callable[[dict[str, Any], str | None], bool], Callable[[], bool] | None]
_senders: dict[str, _SenderEntry] = {}


def register_sender(
    kind: str,
    fn: Callable[[dict[str, Any], str | None], bool],
    *,
    gate: Callable[[], bool] | None = None,
) -> None:
    """Register the sender for a contribution ``kind``.

    :param fn: ``fn(payload, send_id) -> bool`` — perform the network send,
        returning True on success, or :data:`DEFERRED` when the row should
        wait for a later drain without spending a retry.  ``send_id`` is a random per-contribution
        idempotency token (pass it to the endpoint's upsert if it supports
        one).  Must not raise for control flow; the drain treats exceptions as
        a failed send and retries later.
    :param gate: Optional ``gate() -> bool`` consulted by :func:`contribute`;
        when it returns False the contribution is dropped at enqueue (opted
        out).  Omit for kinds that are always on.
    """
    _senders[kind] = (fn, gate)


def _community_sender(payload: dict[str, Any], send_id: str | None) -> bool:
    # Lazy import avoids a module cycle (community_sync imports nothing from
    # here, but keeping the import lazy matches the rest of the file and lets
    # tests patch kiln.community_sync.sync_community_print).
    from kiln.community_sync import sync_community_print

    return sync_community_print(payload, send_id=send_id)


def _community_gate() -> bool:
    from kiln.community_sync import community_opt_in_enabled

    return community_opt_in_enabled()


register_sender(DEFAULT_KIND, _community_sender, gate=_community_gate)


def _default_db_path() -> str:
    """Where the REAL per-user outbox lives, ignoring any override."""
    return os.path.join(os.path.expanduser("~"), ".kiln", "community_outbox.db")


def _db_path() -> str:
    """Co-locate the outbox with kiln.db, honoring the KILN_DB_PATH override
    (so tests can point it at a tmp dir)."""
    base = os.environ.get("KILN_DB_PATH") or os.path.join(
        os.path.expanduser("~"), ".kiln", "kiln.db"
    )
    return os.path.join(os.path.dirname(base) or ".", "community_outbox.db")


def _suppressed_under_test() -> bool:
    """True when a test/CI runner would otherwise touch the REAL outbox.

    Applied at both ends: nothing is enqueued and nothing is sent.  A test
    that points ``KILN_DB_PATH`` at its own directory is never suppressed;
    only the real per-user file is protected.
    """
    if _db_path() != _default_db_path():
        return False
    try:
        from kiln.heartbeat import _is_ci_environment

        return _is_ci_environment()
    except Exception:  # noqa: BLE001 — heartbeat absent, fall back to env
        return any(
            os.environ.get(var) for var in ("CI", "PYTEST_CURRENT_TEST")
        )


def _hosted_aggregate_process() -> bool:
    """True on the shared multi-tenant server, where nothing is enqueued or sent.

    One process serving every tenant is not a user's machine, so a row it
    contributes carries nobody's real print.  Same env flag as the
    heartbeat, applied at both ends of the queue.
    """
    from kiln.runtime_env import is_hosted_multitenant

    return is_hosted_multitenant()


def _db() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        path = _db_path()
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        conn = sqlite3.connect(path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS community_outbox (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                dedupe_key  TEXT UNIQUE NOT NULL,
                payload     TEXT NOT NULL,
                created_at  REAL NOT NULL,
                sent_at     REAL,
                attempts    INTEGER NOT NULL DEFAULT 0,
                last_error  TEXT,
                send_id     TEXT,
                kind        TEXT NOT NULL DEFAULT 'community_print'
            )
            """
        )
        # ``send_id`` (random per-contribution idempotency token) and ``kind``
        # are added to databases created without them.
        # ``dedupe_key`` is the *local* uniqueness guard (no double-queue);
        # ``send_id`` is the *server* idempotency target (a crash-replayed row
        # re-POSTs the same random id, folded to a no-op by the federation
        # unique index).
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(community_outbox)")}
        if "send_id" not in cols:
            conn.execute("ALTER TABLE community_outbox ADD COLUMN send_id TEXT")
        if "kind" not in cols:
            # Constant DEFAULT backfills existing rows to the community kind.
            conn.execute(
                "ALTER TABLE community_outbox ADD COLUMN kind TEXT NOT NULL "
                "DEFAULT 'community_print'"
            )
        conn.execute(
            "UPDATE community_outbox SET send_id = lower(hex(randomblob(16))) "
            "WHERE send_id IS NULL"
        )
        conn.commit()
        _conn = conn
    return _conn


def close() -> None:
    """Close the cached connection.  Used at shutdown and by tests to reset
    between temp databases."""
    global _conn
    with _db_lock:
        if _conn is not None:
            _conn.close()
            _conn = None


def enqueue(dedupe_key: str, record: dict[str, Any], *, kind: str = DEFAULT_KIND) -> bool:
    """Persist a contribution durably.  Idempotent — a duplicate dedupe_key is
    ignored.  Returns True if newly queued, False if already present.

    Holds ``_db_lock`` only for the local INSERT, so it never blocks behind a
    drain's network I/O.

    No-ops under a test/CI runner still pointed at the real per-user
    outbox — see :func:`_suppressed_under_test` — and on the hosted
    multi-tenant server, whose outbox is nobody's machine."""
    if _suppressed_under_test() or _hosted_aggregate_process():
        return False
    with _db_lock:
        conn = _db()
        cur = _retry_on_locked(
            lambda: conn.execute(
                "INSERT OR IGNORE INTO community_outbox "
                "(dedupe_key, payload, created_at, send_id, kind) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    dedupe_key,
                    json.dumps(record, sort_keys=True),
                    time.time(),
                    uuid.uuid4().hex,
                    kind,
                ),
            )
        )
        _retry_on_locked(conn.commit)
        return cur.rowcount > 0


def share_word(print_key: str, word: dict[str, Any]) -> bool:
    """Queue *word*, what is shared about the print under *print_key*
    (:func:`kiln.community_sync.shared_print_record`).

    The first word queues the print's row.  A later one replaces it
    (:func:`_later_word`): the same row under the same ``send_id``, one
    ``revision`` higher, to be sent again whether or not the earlier word
    went.  Returns whether anything was queued: the same word again is not,
    and neither is one that takes back what was never shared.

    Refuses where :func:`enqueue` does.
    """
    from kiln.community_sync import TAKEN_BACK

    if _suppressed_under_test() or _hosted_aggregate_process():
        return False
    with _db_lock:
        conn = _db()
        try:
            if not conn.in_transaction:
                _retry_on_locked(lambda: conn.execute("BEGIN IMMEDIATE"))
            if not print_key.startswith(_OWN_PRINT):
                # A name only stands for a print until its row is reclaimed.
                conn.execute(
                    "DELETE FROM community_outbox WHERE dedupe_key = ? AND sent_at < ?",
                    (print_key, time.time() - _DELIVERED_RETENTION_S),
                )
            held = conn.execute(
                "SELECT payload FROM community_outbox WHERE dedupe_key = ?", (print_key,)
            ).fetchone()
            queued = True
            if held is None:
                queued = word.get("outcome") != TAKEN_BACK
                if queued:
                    conn.execute(
                        "INSERT INTO community_outbox (dedupe_key, payload, created_at, send_id, kind) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (print_key, json.dumps({**word, "revision": 1}, sort_keys=True), time.time(),
                         uuid.uuid4().hex, DEFAULT_KIND),
                    )
            else:
                last = json.loads(held["payload"])
                revision = last.pop("revision", 1)
                later = _later_word(last, word)
                queued = later != last
                if queued:
                    conn.execute(
                        "UPDATE community_outbox SET payload = ?, sent_at = NULL, attempts = 0, last_error = NULL "
                        "WHERE dedupe_key = ?",
                        (json.dumps({**later, "revision": revision + 1}, sort_keys=True), print_key),
                    )
            _retry_on_locked(conn.commit)
            return queued
        except BaseException:
            conn.rollback()
            raise


#: The fields of a shared print that say how it went.  The others say what it
#: was printed on and in.
_HOW_IT_WENT = ("outcome", "quality_grade", "failure_mode", "print_error", "determined_by")


def _source_rank(word: dict[str, Any]) -> int:
    from kiln.persistence import KilnDB

    return KilnDB.DETERMINED_BY_RANK.get(word.get("determined_by"), -1)


def _later_word(last: dict[str, Any], word: dict[str, Any]) -> dict[str, Any]:
    """What is shared about a print once *word* is said after *last*.

    How it went is *word*'s, unless a stronger source settled *last*
    (``KilnDB.DETERMINED_BY_RANK``).  What it was printed on and in is
    *word*'s where it knows, else *last*'s.
    """
    from kiln.community_sync import SHARED_PRINT_FIELDS

    went = word if _source_rank(word) >= _source_rank(last) else last
    out: dict[str, Any] = {}
    for name in SHARED_PRINT_FIELDS:
        if name in _HOW_IT_WENT:
            value = went.get(name)
        else:
            value = next((w[name] for w in (word, last) if w.get(name) not in (None, "unknown")),
                         word.get(name, last.get(name)))
        if value is not None:
            out[name] = value
    return out


def _count_pending() -> int:
    """Rows still eligible for a send (unsent, under the attempt cap)."""
    with _db_lock:
        conn = _db()
        return _retry_on_locked(
            lambda: conn.execute(
                "SELECT COUNT(*) AS n FROM community_outbox "
                "WHERE sent_at IS NULL AND attempts < ?",
                (_MAX_ATTEMPTS,),
            )
        ).fetchone()["n"]


def ensure_senders() -> None:
    """Give every contribution kind a chance to register its sender.

    Called before draining, so every kind has its sender.  No-op when
    kiln-pro isn't installed: free installs have exactly the one built-in
    sender.  Suppressed under a test/CI runner; a test that wants a sender
    registers its own stub.
    """
    if _registration_suppressed():
        logger.debug("community outbox: sender registration suppressed (test/CI)")
        return
    try:
        from kiln_pro.bridge import pro_features

        pro_features.register_community_senders()
    except Exception as exc:  # noqa: BLE001 — no kiln-pro, or a broken module
        logger.debug("community outbox: pro senders unavailable: %s", exc)


def _registration_suppressed() -> bool:
    """True when a test/CI runner would otherwise wire up REAL senders.

    Same env list as :func:`kiln.daily_stats._recording_suppressed`, applied
    at the registration side.
    """
    try:
        from kiln.heartbeat import _is_ci_environment

        return _is_ci_environment()
    except Exception:  # noqa: BLE001 — heartbeat absent, fall back to env
        return any(os.environ.get(v) for v in ("CI", "PYTEST_CURRENT_TEST"))


def purge_delivered(retain_seconds: float = _DELIVERED_RETENTION_S) -> int:
    """Drop rows that are done with — delivered, or dead past the retry cap.

    Delivered rows are removed after *retain_seconds*; dead rows are kept
    longer, as the record that sends were failing, and so is the row of a
    print this computer has its own record of, which a later word about the
    print replaces.
    """
    now = time.time()
    try:
        with _db_lock:
            conn = _db()
            cur = _retry_on_locked(
                lambda: conn.execute(
                    "DELETE FROM community_outbox "
                    "WHERE (sent_at IS NOT NULL AND sent_at < CASE WHEN dedupe_key LIKE ? THEN ? ELSE ? END) "
                    "   OR (sent_at IS NULL AND attempts >= ? AND created_at < ?)",
                    (f"{_OWN_PRINT}%", now - _OWN_PRINT_RETENTION_S, now - retain_seconds,
                     _MAX_ATTEMPTS, now - _DEAD_RETENTION_S),
                )
            )
            removed = cur.rowcount or 0
            _retry_on_locked(conn.commit)
        if removed:
            logger.debug("community outbox: purged %d finished row(s)", removed)
        return removed
    except Exception as exc:  # noqa: BLE001 — housekeeping never breaks a drain
        logger.debug("community outbox purge failed: %s", exc)
        return 0


def drain(batch: int = _DRAIN_BATCH, *, max_rows: int = _DRAIN_MAX_ROWS) -> dict[str, int]:
    """Send queued contributions, dispatching each to its kind's sender.

    Drains REPEATEDLY until the queue is empty, this run has moved
    ``max_rows``, or a whole batch fails.  One batch per call cannot clear
    a backlog: at 50 rows per server start, a large backlog needs hundreds
    of restarts while new rows keep arriving, so the oldest rows are
    rechewed forever and most are never claimed once.

    Stopping on a fully-failed batch is deliberate: when the endpoint is
    down or the machine is offline, walking the whole backlog would burn
    every row's retry budget in a single pass — exactly how a transient
    outage turns into permanently dead rows.  Progress continues, failure
    backs off.

    Best-effort: a failed send stays queued (attempts incremented) for the next
    drain.  Never raises.  Returns ``{sent, failed, remaining, purged}``.

    Concurrency: the network send runs with NO lock held, so a slow/offline
    send never blocks ``enqueue``.  ``_db_lock`` is taken only to claim the
    batch and to record each row's result (committed per row, so a crash
    replays at most one row).  ``_drain_lock`` admits a single drain at a time;
    a second concurrent caller returns ``sent=0`` immediately.
    """
    if _suppressed_under_test() or _hosted_aggregate_process():
        # A test runner pointed at the REAL outbox: ensure_senders() below
        # imports the live senders, which POST to the shared production
        # corpus.  Refuse — a suite must never publish to other users.
        # The hosted multi-tenant box refuses for the same reason from the
        # other side: its rows describe no real machine.
        return {"sent": 0, "failed": 0, "remaining": 0, "purged": 0}
    try:
        from kiln.community_sync import network_sends_suppressed

        wire_guarded = network_sends_suppressed()
    except Exception:  # noqa: BLE001 — guard unavailable, fall through to send
        wire_guarded = False
    if wire_guarded:
        # Under a test runner nothing is sent, whatever KILN_DB_PATH says;
        # checked here, where every sender kind passes.
        # (``KILN_COMMUNITY_TEST_SEND=1`` is the explicit escape for tests
        # that exercise the drain with a mocked sender.)
        return {"sent": 0, "failed": 0, "remaining": _count_pending(), "purged": 0}
    if not _drain_lock.acquire(blocking=False):
        # Another drain owns the queue right now — don't double-send.
        return {"sent": 0, "failed": 0, "remaining": _count_pending(), "purged": 0}
    try:
        ensure_senders()
        sent = failed = 0
        while sent + failed < max_rows:
            passed, missed, deferred = _drain_one_batch(batch)
            sent += passed
            failed += missed
            if passed == 0 or deferred:
                # Nothing moved (the queue is empty or sends are failing),
                # or the endpoint asked us to wait.  Either way, stop — see
                # the docstring.
                break
        purged = purge_delivered()
        return {
            "sent": sent,
            "failed": failed,
            "remaining": _count_pending(),
            "purged": purged,
        }
    finally:
        _drain_lock.release()


def _drain_one_batch(batch: int) -> tuple[int, int, bool]:
    """Claim and send at most *batch* rows.  Returns ``(sent, failed, deferred)``.

    A sender answering :data:`DEFERRED` leaves its row exactly as it was and
    ends the batch: the endpoint asked to wait, and every row behind it would
    meet the same answer.  Assumes the caller holds ``_drain_lock``.
    """
    sent = failed = 0
    # 1) Claim a batch under a short lock — no network here.
    with _db_lock:
        conn = _db()
        rows = _retry_on_locked(
            lambda: conn.execute(
                "SELECT id, dedupe_key, payload, attempts, send_id, kind "
                "FROM community_outbox "
                "WHERE sent_at IS NULL AND attempts < ? ORDER BY id LIMIT ?",
                (_MAX_ATTEMPTS, batch),
            )
        ).fetchall()

    # 2) Send each row with NO lock held; record + commit the result per
    #    row under the lock.  Per-row commit keeps the crash-replay window
    #    to a single row.  The result is recorded only while the row still
    #    says what was sent: a print whose word changed meanwhile stays
    #    queued with the new one.
    for row in rows:
        ok = False
        entry = _senders.get(row["kind"])
        if entry is None:
            # No sender registered for this kind (e.g. kiln-pro not loaded).
            # Treat as a failed send so it retries / eventually surfaces as
            # stuck, rather than silently looping.
            logger.debug(
                "community outbox: no sender for kind=%s (id=%s)",
                row["kind"],
                row["id"],
            )
        else:
            try:
                result = entry[0](json.loads(row["payload"]), row["send_id"])
            except Exception as exc:  # noqa: BLE001 — one bad row must not break the drain
                logger.debug("community outbox send error id=%s: %s", row["id"], exc)
                result = False
            if result is DEFERRED:
                logger.debug("community outbox: endpoint deferred id=%s; stopping", row["id"])
                return sent, failed, True
            ok = bool(result)

        with _db_lock:
            conn = _db()
            if ok:
                _retry_on_locked(
                    lambda r=row, c=conn: c.execute(
                        "UPDATE community_outbox SET sent_at = ? WHERE id = ? AND payload = ?",
                        (time.time(), r["id"], r["payload"]),
                    )
                )
                sent += 1
            else:
                _retry_on_locked(
                    lambda r=row, c=conn: c.execute(
                        "UPDATE community_outbox SET attempts = attempts + 1, "
                        "last_error = ? WHERE id = ? AND payload = ?",
                        ("send failed", r["id"], r["payload"]),
                    )
                )
                failed += 1
                if row["attempts"] + 1 >= _MAX_ATTEMPTS:
                    # First crossing into "stuck": surface it once to the
                    # logs.  Maintainer signal (federation endpoint down?),
                    # never the user.  Only one drain runs at a time, so
                    # row["attempts"]+1 is the post-update value.
                    logger.warning(
                        "community outbox row stuck after %d attempts "
                        "(kind=%s, row=%s) — sends are failing; check "
                        "the federation endpoint, not the user.",
                        _MAX_ATTEMPTS,
                        row["kind"],
                        row["id"],
                    )
            _retry_on_locked(conn.commit)

    return sent, failed, False

def _safe_drain() -> None:
    try:
        drain()
    except Exception as exc:  # noqa: BLE001 — background flush must never crash
        logger.debug("community outbox drain error: %s", exc)


def contribute(
    dedupe_key: str, record: dict[str, Any], *, kind: str = DEFAULT_KIND
) -> dict[str, Any]:
    """Queue a contribution durably and flush it in the background.

    Silent and non-blocking; never raises.  The enqueue is synchronous (the
    durability guarantee — the row is on disk before we return); the send runs
    on a daemon thread.  If that send fails (offline, crash), the row persists
    and is retried by the next drain.  Gated on the kind's registered opt-in
    gate — an opted-out kind enqueues nothing.

    *dedupe_key* names one contribution.  A second one under the same key is
    ignored, except for a print, where a later word replaces the earlier one
    (:func:`share_word`).
    """
    try:
        entry = _senders.get(kind)
        gate = entry[1] if entry else None
        if gate is not None and not gate():
            return {"opted_out": True, "queued": False}
        newly = share_word(dedupe_key, record) if kind == DEFAULT_KIND else enqueue(dedupe_key, record, kind=kind)
        threading.Thread(
            target=_safe_drain, daemon=True, name="kiln-community-outbox-drain"
        ).start()
        return {"queued": newly}
    except Exception as exc:  # noqa: BLE001 — contribution must never break the caller
        logger.debug("community contribute failed (non-fatal): %s", exc)
        return {"queued": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}


# ---------------------------------------------------------------------------
# Print-outcome contributions — ONE key, ONE vocabulary, both callers
# ---------------------------------------------------------------------------
#
# Every path that shares a finished print (the monitors watching it end, the
# queue, a reconnect that settles it, ``record_print_outcome``) calls
# :func:`contribute_print_outcome`, which owns the key and the outcome word, so
# a print that is watched and then recorded is one row.  What this computer
# learns of a shared print afterwards goes through :func:`word_changed`.

#: Every outcome vocabulary that reaches the community pool, mapped to the DB
#: vocabulary in exactly one place.  Absent from this map ⇒ contributes
#: nothing (see :func:`translate_outcome`).
_OUTCOME_TRANSLATION: dict[str, str] = {
    "success": "success",
    "completed": "success",   # monitor vocabulary
    "failed": "failed",
    "partial": "partial",
}


def translate_outcome(outcome: str | None) -> str | None:
    """Map a caller's outcome word to the community DB vocabulary.

    Returns ``None`` — meaning *contribute nothing* — for every word that
    carries no verdict on the print: ``cancelled`` and ``timeout`` (clock and
    user events, not model-quality signals), ``pending`` and ``unknown`` (the
    print is still owed an answer), a mid-print state word, or a word this
    function does not know.
    """
    if not outcome:
        return None
    return _OUTCOME_TRANSLATION.get(str(outcome).strip().lower())


def canonical_printer_model(model: str | None) -> str:
    """One noun per machine model, everywhere the corpus is touched.

    Every writer normalizes here, and the read side applies the same
    function to its query.  ``"Bambu A1"`` → ``"bambu_a1"``; a slug already
    in canonical form passes through unchanged; empty/None → ``"unknown"``.

    The string names the model as shipped; it is not a complete key for a
    modified machine.  Hotend variants declared with
    ``select_printer_variant`` are stored locally in
    ``~/.kiln/local_printer_overrides.json`` and are not federated.
    """
    import re as _re

    slug = _re.sub(r"[^a-z0-9]+", "_", (model or "").strip().lower()).strip("_")
    return slug or "unknown"


def print_contribution_key(
    job_id: str | None,
    geometric_signature: str = "",
    printer_file_name: str | None = None,
) -> str:
    """The dedupe key for ONE physical print, kept on this computer.

    The **job id is the identity** whenever there is one: a job is one print
    run, and it is the single field both contribution paths carry verbatim
    (the monitor reads it off the job, the outcome tool is called with it).

    A printer driven directly, with nothing in Kiln's queue, has no job id;
    there the printer's file name stands in, with the part's signature beside
    it when a caller holds one.  Two prints of one file name with no job id
    are one contribution while the first row is still on disk.

    The key names a row in this computer's own queue and is never sent.
    Returns ``""`` when nothing names the print; a placeholder such as
    ``N/A`` names nothing.
    """
    job = (job_id or "").strip()
    if job:
        return f"print:{job}"
    name = (printer_file_name or "").strip()
    if name.lower() in _NO_FILE_NAME:
        name = ""
    signature = (geometric_signature or "").strip()
    if not name and not signature:
        return ""
    return f"print:sig:{name or signature}:{signature}"


def _own_print_key(row: dict[str, Any]) -> str:
    """The key of a print this computer has its own record of (a
    ``print_outcomes`` row).  Never sent."""
    return f"{_OWN_PRINT}{row['id']}:{int(float(row['created_at']) * 1000)}"


#: A record made this soon before its print's ending (seconds) was made for the
#: ending: it says nothing of when the print started.
_MADE_FOR_THE_ENDING_S = 60.0

#: How long before such a record (seconds) a row under the file's name can
#: still be this print's: a file's name is not one print's alone.
_SHARED_AT_THE_ENDING_S = 300.0


def _take_over(row: dict[str, Any]) -> str:
    """The key of *row*'s print, with a row shared under the print's name
    before this computer had its record renamed to it."""
    key = _own_print_key(row)
    since = by_name_since = float(row["created_at"])
    if float(row.get("ended_at") or time.time()) - since < _MADE_FOR_THE_ENDING_S:
        # A job is one print, so its row is this print's whenever it was
        # shared.  A file's name is every print of that file.
        since -= _DELIVERED_RETENTION_S
        by_name_since -= _SHARED_AT_THE_ENDING_S
    file = str(row.get("file_name") or "")   # as it was started; a printer says it without its folder
    job = print_contribution_key(row.get("job_id"))
    names = (print_contribution_key(None, "", file), print_contribution_key(None, "", os.path.basename(file)))
    with _db_lock:
        conn = _db()
        _retry_on_locked(
            lambda: conn.execute(
                "UPDATE OR IGNORE community_outbox SET dedupe_key = ? WHERE id = (SELECT MAX(id) "
                "FROM community_outbox WHERE kind = ? AND ((dedupe_key = ? AND created_at >= ?) "
                "OR (dedupe_key IN (?, ?) AND created_at >= ?)))",
                (key, DEFAULT_KIND, job, since, *names, by_name_since),
            )
        )
        _retry_on_locked(conn.commit)
    return key


#: A person's grade, as it is shared.
SHARED_GRADES = {"excellent": "A", "good": "B", "acceptable": "C", "poor": "D"}


def _recorded_word(row: dict[str, Any]) -> dict[str, Any] | None:
    """How the print went by this computer's own record of it, or ``None``
    while that is not settled."""
    from kiln.persistence import KilnDB

    outcome = row.get("outcome")
    if not outcome or outcome in KilnDB.UNRESOLVED_OUTCOMES:
        return None
    grade = SHARED_GRADES.get(row.get("quality_grade") or "")
    worked = outcome == "success"
    return {
        "outcome": outcome,
        "determined_by": row.get("determined_by"),
        # A record keeps the cause and the grade of the word before it.
        "failure_mode": None if worked else row.get("failure_mode"),
        "quality_grade": grade if worked or grade not in ("A", "B") else None,
        "print_error": row.get("print_error"),
    }


def _not_shared_because(word: dict[str, Any], row: dict[str, Any], db: Any = None) -> str | None:
    """Why *word* about the print of *row* (``{}`` when this computer has no
    record of it) is not shared, or ``None`` when it is.

    Shared: a print that worked, a print that came out bad, and a print its
    printer stopped by itself, each with who said so.  Not shared: a canceled
    print, one whose ending is not known, one something outside the printer
    stopped, and a bad print on a printer the person had marked as needing
    repair (:func:`kiln.failure_vocabulary.excused_by_repair`).  A printer's
    own stop is shared from the record of it or from someone who was there,
    never from a watcher alone, which can lose sight of a print still running.
    """
    from kiln.failure_vocabulary import SAW_THE_PART, ending_verdict, excused_by_repair
    from kiln.persistence import KilnDB

    outcome, cause, who = translate_outcome(word.get("outcome")), word.get("failure_mode"), word.get("determined_by")
    cause = cause if isinstance(cause, str) else None
    verdict = ending_verdict(outcome, cause, who)
    if verdict is None:
        return "non_quality_outcome"
    if verdict == "success":
        return None
    if verdict == "machine_stop":
        seen = who in SAW_THE_PART or (who in KilnDB.VALID_DETERMINED_BY and _recorded_word(row) is not None)
        return None if seen else "not_about_the_print"
    if verdict != "bad_print":
        return "not_about_the_print"
    try:
        if row.get("machine_fingerprint") and excused_by_repair(
            outcome, cause, who, machine_fingerprint=row.get("machine_fingerprint"),
            started_at=row.get("created_at"), repair_windows=(db or _local_db()).repair_windows(),
        ):
            return "printer_marked_for_repair"
    except Exception:  # noqa: BLE001 -- a repair record that cannot be read sets nothing aside
        logger.debug("repair record not read for a contribution", exc_info=True)
    return None


def contribute_print_outcome(
    *,
    outcome: str,
    geometric_signature: str = "",
    geometric_signature_v2: str | None = None,
    job_id: str | None = None,
    printer_file_name: str | None = None,
    printer_model: str | None = None,
    material: str | None = None,
    nozzle_diameter_mm: float | None = None,
    print_time_seconds: int | None = None,
    print_error: int | None = None,
    extra: dict[str, Any] | None = None,
    determined_by: str | None = None,
    row_id: int | None = None,
    printer_name: str | None = None,
) -> dict[str, Any]:
    """Contribute one finished print to the community pool.

    The single door for print-outcome contributions: it translates the
    caller's vocabulary, names the print, and hands the record to
    :func:`contribute` (durable, opt-in-gated, non-blocking).

    What is queued is :func:`kiln.community_sync.shared_print_record` of the
    print: the printer model, the material, the nozzle size, how it went and
    who said so.  A signature of the part, its settings and its print time
    are accepted and are not queued; the signature is
    used only to tell two unnamed prints apart in this computer's own queue.
    ``extra`` may add the caller's grade and failure word, applied UNDER the
    fields this function owns, so no caller can put a different outcome word
    into the payload.

    ``print_error`` is the raw firmware code the print tripped, and is set
    here, like the outcome word.

    The print is this computer's own record of it when there is one: the row
    *row_id*, or the one *job_id* or the file name (on *printer_name*, when
    named) finds.  How it went is then what the record says, unless
    *determined_by*, who settled what the caller says, is a stronger source.
    Which prints are shared is :func:`_not_shared_because`.

    :returns: ``{"contributed": False, "reason": ...}`` when the print is not
        shared, nothing names it, the user is opted out, or the enqueue
        failed; else ``{"contributed": True, ...}`` merged with the outbox
        result (``queued`` False there means the same was already queued).
    """
    from kiln import print_keeping

    # Print history kept on this computer only is never pooled.
    if print_keeping.account_choice() == print_keeping.COMPUTER:
        return {"contributed": False, "reason": "kept_on_this_computer"}
    from kiln.community_sync import shared_print_record

    if translate_outcome(outcome) is None:
        return {"contributed": False, "reason": "non_quality_outcome"}
    row = _own_row(job_id, printer_file_name, row_id=row_id, printer_name=printer_name)
    if row and not print_keeping.may_leave(row, printer_name=printer_name):
        return {"contributed": False, "reason": "kept_on_this_computer"}
    word: dict[str, Any] = {
        **(extra or {}), "outcome": outcome, "determined_by": determined_by, "print_error": print_error,
    }
    recorded = _recorded_word(row)
    if recorded is not None and _source_rank(recorded) >= _source_rank(word):
        word.update(recorded)
    reason = _not_shared_because(word, row)
    if reason is not None:
        return {"contributed": False, "reason": reason}
    if row and time.time() - float(row["created_at"]) > _OWN_PRINT_RETENTION_S:
        # It may have been shared, and what it was shared under is forgotten.
        return {"contributed": False, "reason": "too_long_ago"}
    key = _take_over(row) if row else print_contribution_key(job_id, str(geometric_signature or ""), printer_file_name)
    if not key:
        return {"contributed": False, "reason": "no_identity"}

    word["outcome"] = mapped = translate_outcome(word["outcome"])
    nozzle = _nozzle_size(nozzle_diameter_mm if nozzle_diameter_mm is not None else word.get("nozzle_diameter_mm"))
    # Normalized through the same helper the local column uses, so a code
    # means the same thing in the corpus as it does in the row it came from.
    # Absent when there is none: 0 is a printer saying it has no fault to
    # name, and a corpus counting those as a fault would report one on every
    # clean print.
    from kiln.persistence import normalize_print_error

    word["print_error"] = normalize_print_error(word["print_error"])
    result = contribute(key, shared_print_record({
        **word,
        **_printed_on(row, printer_model=printer_model, material=material, nozzle_diameter_mm=nozzle),
    }))
    # A row already on disk under this key IS contributed (by the path that
    # got here first) — that is the collapse working.  Opted out or a failed
    # enqueue is not, and this dict is the only place a maintainer would ever
    # see the difference.
    contributed = not (result.get("opted_out") or result.get("error"))
    return {
        "contributed": contributed,
        "outcome": mapped,
        **result,
    }


def _printed_on(
    row: dict[str, Any], *, printer_model: str | None = None, material: str | None = None,
    nozzle_diameter_mm: float | None = None,
) -> dict[str, Any]:
    """What the print of *row* was printed on and in, as it is shared."""
    return {
        # Normalized HERE, where every path passes through, so the corpus
        # never again holds two spellings of one machine.
        "printer_model": canonical_printer_model(printer_model or row.get("printer_model")),
        # The plastic on the print's own row, before what the caller took it for.
        "material": row.get("material_type") or material or "unknown",
        "nozzle_diameter_mm": nozzle_diameter_mm or _nozzle_size(row.get("nozzle_diameter_mm")),
    }


def word_changed(row: dict[str, Any], db: Any) -> dict[str, Any]:
    """Share how the print of *row*, *db*'s record of it, went again, when it
    was shared and the record now says something else.

    A print that would not be shared now (:func:`_not_shared_because`) is
    taken back.  One that was never shared stays unshared: only
    :func:`contribute_print_outcome` shares a print for the first time.
    """
    from kiln import print_keeping
    from kiln.community_sync import TAKEN_BACK, shared_print_record

    if _suppressed_under_test() or _hosted_aggregate_process() or not os.path.exists(_db_path()):
        return {"contributed": False, "reason": "not_shared"}
    key = _take_over(row)
    with _db_lock:
        shared = _db().execute("SELECT 1 FROM community_outbox WHERE dedupe_key = ?", (key,)).fetchone()
    if shared is None or row.get("outcome") == "pending":
        return {"contributed": False, "reason": "not_shared"}
    if not print_keeping.may_leave(row):
        return {"contributed": False, "reason": "kept_on_this_computer"}
    word = _recorded_word(row) or {"determined_by": row.get("determined_by")}
    if _not_shared_because(word, row, db) is not None:
        word = {"outcome": TAKEN_BACK, "determined_by": word["determined_by"]}
    return contribute(key, shared_print_record({**word, **_printed_on(row)}))


def forget_prints(rows: list[dict[str, Any]]) -> None:
    """Drop what this computer holds about having shared the prints of *rows*
    (each a print row's ``id`` and ``created_at``), what was still to be sent
    included."""
    if _suppressed_under_test() or not rows or not os.path.exists(_db_path()):
        return
    with _db_lock:
        conn = _db()
        _retry_on_locked(
            lambda: conn.executemany(
                "DELETE FROM community_outbox WHERE dedupe_key = ?", [(_own_print_key(row),) for row in rows],
            )
        )
        _retry_on_locked(conn.commit)


#: What a printer reports when it has no file name to give.
_NO_FILE_NAME = frozenset({"n/a", "na", "none", "null", "unknown", "-"})


def _nozzle_size(value: Any) -> float | None:
    """A nozzle size in mm a printer could carry, or ``None``."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return round(value, 2) if 0.05 <= value <= 3.0 else None


def _local_db() -> Any:
    """This install's own print database."""
    from kiln.persistence import get_db

    return get_db()


#: How long after it ended a print's row is still the one a result with no
#: job id is about (seconds).
_JUST_ENDED_S = 600.0


def _own_row(
    job_id: str | None, printer_file_name: str | None, *, row_id: int | None = None, printer_name: str | None = None,
) -> dict[str, Any]:
    """This print's own local record, or ``{}``: the row *row_id*, else the
    row of that job id, else the row of that file (on *printer_name*, when
    named) while it is printing or has just ended.

    The nozzle size and the plastic are read from it, as the start wrote
    them.  Nothing is assumed in its place, and no printer or network is
    asked.  The local record is not read on Kiln's shared multi-tenant
    server, nor when that posture cannot be determined.
    """
    try:
        from kiln.runtime_env import is_hosted_multitenant

        if is_hosted_multitenant():
            return {}
        db = _local_db()
        if isinstance(row_id, int):
            return db.print_outcome_row(row_id) or {}
        row = db.get_print_outcome(job_id) if job_id else None
        if row is None and (job_id or printer_file_name):
            row = db.print_row_for_ending(job_id, printer_file_name, printer_name=printer_name)
            ended = (row or {}).get("ended_at")
            if row is not None and row.get("outcome") != "pending" and not (
                isinstance(ended, (int, float)) and time.time() - ended <= _JUST_ENDED_S
            ):
                row = None  # an earlier print of the same file
        return row or {}
    except Exception:  # noqa: BLE001 -- a failed read shares nothing of the row
        logger.debug("own print row not read for a contribution", exc_info=True)
        return {}


def newest_row_id(job_id: str | None, printer_file_name: str | None, printer_name: str | None) -> int | None:
    """The row id of the newest print of that job or file on *printer_name*
    (on any printer when it is not named) in this computer's own record, or
    ``None``: the print a watcher of that printer just saw end."""
    try:
        from kiln.runtime_env import is_hosted_multitenant

        if is_hosted_multitenant():
            return None
        row = _local_db().print_row_for_ending(job_id, printer_file_name, printer_name=printer_name)
        return row["id"] if row else None
    except Exception:  # noqa: BLE001 -- as a print with no record
        logger.debug("own print row not found for a watched ending", exc_info=True)
        return None


def status() -> dict[str, int]:
    """Maintainer-only health view: contribution counts by state (across all
    kinds).  Never user-facing.  ``stuck`` > 0 means sends are failing past
    _MAX_ATTEMPTS — investigate the federation endpoint, not the user."""
    with _db_lock:
        conn = _db()

        def c(sql: str, params: tuple = ()) -> int:
            return _retry_on_locked(lambda: conn.execute(sql, params)).fetchone()["c"]

        return {
            "pending": c(
                "SELECT COUNT(*) AS c FROM community_outbox "
                "WHERE sent_at IS NULL AND attempts < ?",
                (_MAX_ATTEMPTS,),
            ),
            "sent": c("SELECT COUNT(*) AS c FROM community_outbox WHERE sent_at IS NOT NULL"),
            "stuck": c(
                "SELECT COUNT(*) AS c FROM community_outbox "
                "WHERE sent_at IS NULL AND attempts >= ?",
                (_MAX_ATTEMPTS,),
            ),
            "total": c("SELECT COUNT(*) AS c FROM community_outbox"),
        }
