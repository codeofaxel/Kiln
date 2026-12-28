"""Persistence layer for Kiln.

Provides durable storage for jobs, events, printers, and settings so that
state survives process restarts.  The database is created automatically at
``~/.kiln/kiln.db`` (override with the ``KILN_DB_PATH`` environment
variable).

The storage layer is backend-agnostic: all database operations flow through
a :class:`StorageBackend` protocol so that the default SQLite implementation
can be swapped for Postgres (or another engine) in multi-node deployments
without touching the higher-level :class:`KilnDB` logic.

The default backend uses only stdlib modules (``sqlite3``, ``json``, ``os``,
``threading``).  An optional :class:`PostgresBackend` is available when
``psycopg2`` is installed (``pip install kiln3d[postgres]``).

Example::

    db = get_db()
    db.save_job({"id": "abc123", "file_name": "benchy.gcode", "status": "queued", ...})
    job = db.get_job("abc123")
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import logging
import os
import sqlite3
import stat
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from pathlib import Path
from typing import Any, Protocol

from kiln import print_accounts, print_asked_from
from kiln.failure_vocabulary import (
    ABOUT_THE_MACHINE,
    FAILED_OUTCOMES,
    OUTSIDE_CAUSES,
    PRINTER_LOG,
    judged_ending_sql,
)
from kiln.plain_words import listed as _listed

logger = logging.getLogger(__name__)


def _sql_words(values: frozenset[str]) -> str:
    """A fixed vocabulary as a SQL ``IN`` list (sorted, so the text is stable)."""
    return ", ".join(f"'{v}'" for v in sorted(values))

# ---------------------------------------------------------------------------
# Default DB location
# ---------------------------------------------------------------------------

_DEFAULT_DB_DIR = os.path.join(str(Path.home()), ".kiln")
_DEFAULT_DB_PATH = os.path.join(_DEFAULT_DB_DIR, "kiln.db")


def _file_stem_token(file_name: str | None) -> str:
    """Normalize a print file reference for start-vs-end matching.

    The start side holds a local path ("/tmp/ashtray.gcode.3mf"); the end
    side holds the printer's own job label ("ashtray").  Comparing the
    lowercased basename with ALL extensions stripped lets the two sides
    agree without either knowing the other's naming.
    """
    base = os.path.basename(str(file_name or "")).strip().lower()
    if not base:
        return ""
    while True:
        stem, ext = os.path.splitext(base)
        if not ext or not stem:
            return base
        base = stem


def normalize_print_error(value: Any) -> int | None:
    """Coerce a firmware error code for storage.  ``None`` means "no code".

    Zero collapses to NULL on purpose: a printer reporting ``print_error=0``
    is saying it has no fault to name, which is what NULL already means in
    this column.  Kept apart, every clean print would file a literal 0 and
    every reader would have to remember to exclude it — the shape that
    turns a column meant for counting faults into one that mostly counts
    their absence.  Anything that cannot be read as an integer blanks
    rather than storing: this column exists to be grouped and counted, and
    a value nobody can group is worse than an honest blank.  A code that
    arrived as a digit string still counts as a code; ``True`` does not,
    since Python would otherwise file it as fault number 1.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        code = int(value)
    except (TypeError, ValueError):
        return None
    return code or None


#: Where a test/CI run's writes go instead of the user's real database.
#: Per interpreter, so a suite still gets a working DB that persists across
#: the run — just not the one holding somebody's print history.
_TEST_DB_PATH = os.path.join(
    tempfile.gettempdir(), f"kiln-test-{os.getpid()}.db"
)


def _redirect_if_test_runner(path: str) -> str:
    """Keep a test run out of the user's real ``~/.kiln/kiln.db``.

    Only the DEFAULT path is redirected.  A test that points ``KILN_DB_PATH``
    at its own file is asking to exercise persistence and gets exactly that.
    """
    if path != _DEFAULT_DB_PATH:
        return path
    try:
        from kiln.heartbeat import _is_ci_environment

        testing = _is_ci_environment()
    except Exception:  # noqa: BLE001 — heartbeat absent, fall back to env
        testing = any(
            os.environ.get(var) for var in ("CI", "PYTEST_CURRENT_TEST")
        )
    if not testing:
        return path
    logger.warning(
        "test/CI run redirected off the real kiln.db → %s", _TEST_DB_PATH
    )
    return _TEST_DB_PATH


#: What setting Kiln up leaves in its folder before it has a database.
#: Anything else there was written by using it.
_SETUP_LEAVES = frozenset({
    "config.yaml", "daily_stats.json", "installation_id", "logs", "bridge_restart.lock",
    "update_check.json", "auth_tokens.json", "sharing.json", "kiln.db.setup.lock",
})
_A_DAY_S = 24 * 60 * 60.0


def _first_on_this_computer(db_path: str) -> bool:
    """Whether the database about to be made at *db_path* is Kiln's first
    here: there is none, and Kiln's folder holds nothing but what setting it
    up leaves, all of it less than a day old.  ``False`` whenever that cannot
    be told, for any database but Kiln's own, and on the shared servers."""
    from kiln.runtime_env import is_hosted_multitenant

    try:
        if is_hosted_multitenant() or os.path.exists(db_path) or db_path in (_TEST_DB_PATH, ":memory:"):
            return False
        if db_path != _db_path_in_force():
            return False
        own = Path.home() / ".kiln"
        oldest = time.time() - _A_DAY_S
        return all(
            path.relative_to(home).parts[0] in _SETUP_LEAVES and path.stat().st_mtime > oldest
            for home in {own, Path(os.environ.get("KILN_HOME", "").strip() or own)}
            for path in home.rglob("*") if not path.is_dir()
        )
    except Exception:  # noqa: BLE001 -- a folder that cannot be read is not a new one
        return False


def _begin_record_of_own_models() -> None:
    """Kiln has written nothing on this computer yet, so its record of the
    models it writes is whole from the beginning
    (:data:`kiln.print_lineage.MADE_SINCE_KEY`).  Never raises."""
    try:
        from kiln import print_lineage

        with print_lineage._lock:
            print_lineage._save({**print_lineage._load(), print_lineage.MADE_SINCE_KEY: 0.0})
    except Exception:  # noqa: BLE001 -- the record begins at its first line instead
        logger.debug("the record of Kiln's own models was not begun", exc_info=True)


# SQL parameter type accepted by both sqlite3 and typical DB-API adapters.
_SqlParams = Sequence[Any] | dict[str, Any]


# ---------------------------------------------------------------------------
# Storage backend abstraction
# ---------------------------------------------------------------------------


class _CursorLike(Protocol):
    """Minimal cursor interface used by :class:`KilnDB`.

    Matches the subset of :pep:`249` (DB-API 2.0) that the persistence layer
    actually relies on.  Both ``sqlite3.Cursor`` and any Postgres cursor
    wrapper satisfy this naturally.
    """

    @property
    def lastrowid(self) -> int | None: ...

    @property
    def rowcount(self) -> int: ...

    def fetchone(self) -> Any | None: ...

    def fetchall(self) -> list[Any]: ...


class StorageBackend(Protocol):
    """Protocol defining the database operations :class:`KilnDB` depends on.

    The default implementation is :class:`SQLiteBackend`.  A future
    ``PostgresBackend`` could implement this same protocol to support
    multi-node / cloud deployments without changing any of the higher-level
    persistence logic.

    All methods mirror a subset of the :pep:`249` DB-API 2.0 connection
    interface, keeping the contract small and easy to satisfy.
    """

    def execute(self, sql: str, parameters: _SqlParams = ..., /) -> _CursorLike:
        """Execute a single SQL statement and return a cursor-like object."""
        ...

    def executemany(self, sql: str, seq_of_parameters: Sequence[_SqlParams], /) -> _CursorLike:
        """Execute a SQL statement against all parameter sequences."""
        ...

    def executescript(self, sql_script: str, /) -> _CursorLike:
        """Execute multiple SQL statements in one call (DDL bootstrap)."""
        ...

    def commit(self) -> None:
        """Commit the current transaction."""
        ...

    def close(self) -> None:
        """Close the underlying connection."""
        ...

    def cursor(self) -> _CursorLike:
        """Return a new cursor object."""
        ...


# SQLite serializes writers: under multiple concurrent Kiln sessions
# sharing ~/.kiln, a write can outlast ``busy_timeout`` and surface as
# ``sqlite3.OperationalError: database is locked``.  Dropping the write
# loses data — e.g. a completed-print outcome or a community contribution.
# A BUSY/LOCKED error means the statement never applied, so retrying with
# backoff is safe and lets the write land once the lock clears.
_SQLITE_LOCK_RETRY_ATTEMPTS = 4
_SQLITE_LOCK_RETRY_BASE_S = 0.1
_SQLITE_LOCK_RETRY_MAX_S = 1.0

#: How long a saved ending waits for its shared copy (seconds), and the waits
#: before each later try while that copy cannot be written.
_SHARE_AGAIN_WAIT_S = 2.0
_SHARE_AGAIN_RETRY_S = (30.0, 120.0, 600.0)


def _is_sqlite_locked(exc: sqlite3.OperationalError) -> bool:
    """True for the transient 'database is locked' / 'database is busy' errors."""
    msg = str(exc).lower()
    return "database is locked" in msg or "database is busy" in msg


def _retry_on_locked(operation: Callable[[], Any]) -> Any:
    """Run ``operation``; retry a transient SQLite lock with exponential
    backoff.  Non-lock ``OperationalError``\\s propagate immediately."""
    delay = _SQLITE_LOCK_RETRY_BASE_S
    for attempt in range(_SQLITE_LOCK_RETRY_ATTEMPTS):
        try:
            return operation()
        except sqlite3.OperationalError as exc:
            if not _is_sqlite_locked(exc) or attempt == _SQLITE_LOCK_RETRY_ATTEMPTS - 1:
                raise
            time.sleep(delay)
            delay = min(delay * 2, _SQLITE_LOCK_RETRY_MAX_S)


@contextlib.contextmanager
def _set_up_by_one_kiln(db_path: str) -> Iterator[None]:
    """Hold the setting up of the database at *db_path* for the block, so Kilns
    that start together set it up one at a time."""
    from kiln.file_lock import DEFAULT_WINDOWS_WAIT_S, exclusive_file_lock

    # The directory comes first: the lock and the database both live in it.
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    try:
        beside = open(f"{db_path}.setup.lock", "a+b")  # noqa: SIM115 -- closed by the block below
    except OSError:
        logger.debug("the database at %s is set up without a lock", db_path, exc_info=True)
        yield
        return
    with beside, exclusive_file_lock(beside, timeout=DEFAULT_WINDOWS_WAIT_S):
        yield


class SQLiteBackend:
    """Default :class:`StorageBackend` implementation backed by ``sqlite3``.

    Wraps a ``sqlite3.Connection`` and exposes only the methods required by
    the :class:`StorageBackend` protocol.  Construction mirrors the original
    ``KilnDB`` setup (WAL mode, busy timeout, Row factory).  Write methods
    retry on transient lock contention via :func:`_retry_on_locked`.
    """

    def __init__(self, db_path: str) -> None:
        self._conn: sqlite3.Connection = sqlite3.connect(
            db_path,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        # 10s of in-SQLite waiting before it raises; _retry_on_locked adds
        # application-level retries on top so a contended write is never
        # silently dropped (the failure mode that loses community data).
        self._conn.execute("PRAGMA busy_timeout=10000")

    # -- StorageBackend interface ------------------------------------------

    def execute(self, sql: str, parameters: _SqlParams = (), /) -> sqlite3.Cursor:
        return _retry_on_locked(lambda: self._conn.execute(sql, parameters))

    def executemany(self, sql: str, seq_of_parameters: Sequence[_SqlParams], /) -> sqlite3.Cursor:
        return _retry_on_locked(lambda: self._conn.executemany(sql, seq_of_parameters))

    def executescript(self, sql_script: str, /) -> sqlite3.Cursor:
        # Not retried: scripts run multiple statements (schema/migrations at
        # startup, low contention) where a mid-script retry could re-apply.
        return self._conn.executescript(sql_script)

    def commit(self) -> None:
        _retry_on_locked(self._conn.commit)

    def rollback(self) -> None:
        self._conn.rollback()

    def close(self) -> None:
        self._conn.close()

    def cursor(self) -> sqlite3.Cursor:
        return self._conn.cursor()


# ---------------------------------------------------------------------------
# PostgreSQL backend (optional — requires psycopg2)
# ---------------------------------------------------------------------------


class _PgDictCursor:
    """Thin wrapper around a ``psycopg2`` cursor that makes rows behave like
    ``sqlite3.Row`` — i.e. indexable by column name via ``row["col"]``.

    :class:`KilnDB` calls ``dict(row)`` everywhere, so each row must support
    both integer indexing and key-based access.
    """

    def __init__(self, real_cursor: Any) -> None:
        self._cur = real_cursor

    # -- Passthrough properties --
    @property
    def lastrowid(self) -> int | None:
        return self._cur.lastrowid if hasattr(self._cur, "lastrowid") else None

    @property
    def rowcount(self) -> int:
        return self._cur.rowcount

    @property
    def description(self) -> Any:
        return self._cur.description

    # -- Row helpers --

    def _wrap_row(self, row: Any) -> Any:
        """Wrap a raw tuple row into a dict-like object."""
        if row is None or self._cur.description is None:
            return row
        cols = [d[0] for d in self._cur.description]
        return _DictRow(cols, row)

    def fetchone(self) -> Any | None:
        row = self._cur.fetchone()
        return self._wrap_row(row)

    def fetchall(self) -> list[Any]:
        rows = self._cur.fetchall()
        if not rows or self._cur.description is None:
            return rows
        cols = [d[0] for d in self._cur.description]
        return [_DictRow(cols, r) for r in rows]


class _DictRow:
    """Lightweight row that supports both ``row["col"]`` and ``row[0]`` access,
    plus ``dict(row)`` and iteration — matching ``sqlite3.Row`` behavior.
    """

    __slots__ = ("_cols", "_values")

    def __init__(self, cols: list[str], values: tuple) -> None:
        self._cols = cols
        self._values = values

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, int):
            return self._values[key]
        try:
            idx = self._cols.index(key)
        except ValueError:
            raise KeyError(key) from None
        return self._values[idx]

    def __iter__(self):
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def keys(self) -> list[str]:
        return list(self._cols)

    def values(self) -> tuple:
        return self._values

    def items(self):
        return zip(self._cols, self._values, strict=False)


class PostgresBackend:
    """Optional :class:`StorageBackend` implementation backed by ``psycopg2``.

    Translates the SQLite SQL dialect used by :class:`KilnDB` into
    PostgreSQL-compatible SQL on the fly so that the higher-level persistence
    code does not need any conditional logic.

    :param dsn: PostgreSQL connection string.  Falls back to the
        ``KILN_POSTGRES_DSN`` environment variable when ``None``.
    :raises RuntimeError: If ``psycopg2`` is not installed.
    :raises ValueError: If no DSN is provided and the env var is unset.
    """

    def __init__(self, dsn: str | None = None) -> None:
        try:
            import psycopg2  # noqa: F811
        except ImportError:
            raise RuntimeError("psycopg2 is required for PostgreSQL support: pip install psycopg2-binary") from None

        self._dsn = dsn or os.environ.get("KILN_POSTGRES_DSN", "")
        if not self._dsn:
            raise ValueError("PostgreSQL DSN required — pass dsn= or set KILN_POSTGRES_DSN")

        self._psycopg2 = psycopg2
        self._conn = psycopg2.connect(self._dsn)
        self._conn.autocommit = False

    # -- SQL dialect translation helpers ------------------------------------

    @staticmethod
    def _translate_placeholders(sql: str) -> str:
        """Convert SQLite ``?`` positional placeholders to Postgres ``%s``.

        Skips ``?`` characters inside single-quoted string literals to avoid
        corrupting embedded text values.
        """
        result: list[str] = []
        in_string = False
        for ch in sql:
            if ch == "'" and not in_string:
                in_string = True
                result.append(ch)
            elif ch == "'" and in_string:
                in_string = False
                result.append(ch)
            elif ch == "?" and not in_string:
                result.append("%s")
            else:
                result.append(ch)
        return "".join(result)

    @staticmethod
    def _translate_ddl(sql: str) -> str:
        """Translate SQLite DDL idioms to PostgreSQL equivalents."""
        import re

        # INTEGER PRIMARY KEY AUTOINCREMENT → SERIAL PRIMARY KEY
        sql = re.sub(
            r"INTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT",
            "SERIAL PRIMARY KEY",
            sql,
            flags=re.IGNORECASE,
        )
        # DATETIME DEFAULT CURRENT_TIMESTAMP → TIMESTAMP DEFAULT NOW()
        sql = re.sub(
            r"DATETIME\s+DEFAULT\s+CURRENT_TIMESTAMP",
            "TIMESTAMP DEFAULT NOW()",
            sql,
            flags=re.IGNORECASE,
        )
        # INSERT OR REPLACE → Postgres upsert not needed at DDL level but
        # some statements leak through executescript; leave for execute().
        # INSERT OR IGNORE → handled in execute().
        return sql

    @staticmethod
    def _translate_dml(sql: str) -> str:
        """Translate SQLite DML idioms to PostgreSQL equivalents."""
        import re

        # INSERT OR REPLACE → INSERT ... ON CONFLICT DO UPDATE
        # For tables using a single PRIMARY KEY, we extract the table name
        # and column list to build a proper ON CONFLICT clause.
        or_replace = re.match(
            r"INSERT\s+OR\s+REPLACE\s+INTO\s+(\w+)\s*\(([^)]+)\)\s*VALUES\s*\((.+)\)",
            sql,
            re.IGNORECASE | re.DOTALL,
        )
        if or_replace:
            table = or_replace.group(1)
            cols_str = or_replace.group(2)
            vals_str = or_replace.group(3)
            cols = [c.strip() for c in cols_str.split(",")]
            # Build SET clause for all non-PK columns.
            set_parts = [f"{c} = EXCLUDED.{c}" for c in cols[1:]]
            # Use first column as the conflict target (it is the PK for all
            # tables in the Kiln schema).
            pk = cols[0]
            sql = (
                f"INSERT INTO {table} ({cols_str}) VALUES ({vals_str}) "
                f"ON CONFLICT ({pk}) DO UPDATE SET {', '.join(set_parts)}"
            )
            return sql

        # INSERT OR IGNORE → INSERT ... ON CONFLICT DO NOTHING
        has_or_ignore = bool(re.search(r"INSERT\s+OR\s+IGNORE\s+INTO", sql, re.IGNORECASE))
        if has_or_ignore:
            sql = re.sub(
                r"INSERT\s+OR\s+IGNORE\s+INTO",
                "INSERT INTO",
                sql,
                flags=re.IGNORECASE,
            )
            sql = sql.rstrip().rstrip(";")
            sql += " ON CONFLICT DO NOTHING"
        return sql

    def _translate_sql(self, sql: str) -> str:
        """Full translation pipeline for a single SQL statement."""
        sql = self._translate_placeholders(sql)
        sql = self._translate_dml(sql)
        return sql

    # -- StorageBackend interface ------------------------------------------

    def execute(self, sql: str, parameters: _SqlParams = (), /) -> _PgDictCursor:
        translated = self._translate_sql(sql)
        # Convert dict parameters with :name style to %(name)s for psycopg2.
        if isinstance(parameters, dict):
            import re

            translated = re.sub(r":(\w+)", r"%(\1)s", translated)
        cur = self._conn.cursor()
        cur.execute(translated, parameters)
        return _PgDictCursor(cur)

    def executemany(self, sql: str, seq_of_parameters: Sequence[_SqlParams], /) -> _PgDictCursor:
        translated = self._translate_sql(sql)
        if seq_of_parameters and isinstance(seq_of_parameters[0], dict):
            import re

            translated = re.sub(r":(\w+)", r"%(\1)s", translated)
        cur = self._conn.cursor()
        cur.executemany(translated, seq_of_parameters)
        return _PgDictCursor(cur)

    def executescript(self, sql_script: str, /) -> _PgDictCursor:
        """Execute a multi-statement SQL script.

        PostgreSQL does not have a native ``executescript`` — we translate DDL
        idioms, split on ``;``, and execute each statement individually.
        """
        translated = self._translate_ddl(sql_script)
        translated = self._translate_placeholders(translated)
        cur = self._conn.cursor()
        for stmt in translated.split(";"):
            stmt = stmt.strip()
            if stmt:
                cur.execute(stmt)
        return _PgDictCursor(cur)

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()

    def close(self) -> None:
        self._conn.close()

    def cursor(self) -> _PgDictCursor:
        return _PgDictCursor(self._conn.cursor())


#: Age-out setting for a machine's past print results, used when the fleet
#: rollup weighs how a machine has been doing.
FADE_HALF_LIFE_PRINTS = 20

#: How many of a machine's most recent settled prints, of any version, say
#: how it is doing right now (``machine_recent``).
RECENT_PRINTS = 10


def _relabel_printer_log_copies(conn: StorageBackend, prefixes: Sequence[str]) -> None:
    """Give :data:`kiln.failure_vocabulary.PRINTER_LOG` to every job copied
    from a printer's own log (its ``job_id`` starts with one of *prefixes*)
    that still carries ``inferred``.

    It writes only while such a row exists, so a store with none opens
    without a write, whichever door opens it first.  A row a person answered
    for carries their own label and is never matched.
    """
    for prefix in prefixes:
        match = f"substr(job_id, 1, {len(prefix)}) = '{prefix}' AND determined_by = 'inferred'"
        if conn.execute(f"SELECT 1 FROM print_outcomes WHERE {match} LIMIT 1").fetchone() is None:
            continue
        conn.execute(f"UPDATE print_outcomes SET determined_by = '{PRINTER_LOG}' WHERE {match}")


class KilnDB:
    """Thread-safe persistence wrapper for Kiln.

    All database I/O is routed through a :class:`StorageBackend` instance,
    making it possible to swap the underlying engine (SQLite, Postgres, etc.)
    without altering any of the query logic.

    Parameters:
        db_path: Filesystem path for the SQLite database file.  Defaults to
            the value of ``KILN_DB_PATH`` or ``~/.kiln/kiln.db``.
            Ignored when *backend* is provided.
        backend: Optional pre-built :class:`StorageBackend`.  When ``None``
            (the default), auto-detects from ``KILN_POSTGRES_DSN`` env var.
            If that var is set a :class:`PostgresBackend` is used; otherwise
            a :class:`SQLiteBackend` is created from *db_path*.
    """

    def __init__(
        self,
        db_path: str | None = None,
        *,
        backend: StorageBackend | None = None,
    ) -> None:
        self._db_path = db_path or os.environ.get("KILN_DB_PATH", _DEFAULT_DB_PATH)
        self._db_path = _redirect_if_test_runner(self._db_path)
        in_a_file = backend is None and not os.environ.get("KILN_POSTGRES_DSN")
        with _set_up_by_one_kiln(self._db_path) if in_a_file else contextlib.nullcontext():
            self._open_and_set_up(backend)

    def _open_and_set_up(self, backend: StorageBackend | None) -> None:
        """Open the database, and give it every table and column this version uses."""
        self._is_postgres = False

        if backend is not None:
            self._conn: StorageBackend = backend
            self._is_postgres = isinstance(backend, PostgresBackend)
            logger.info(
                "KilnDB using explicit %s backend",
                "PostgreSQL" if self._is_postgres else type(backend).__name__,
            )
        elif os.environ.get("KILN_POSTGRES_DSN"):
            self._conn = PostgresBackend()
            self._is_postgres = True
            logger.info("KilnDB using PostgreSQL backend (from KILN_POSTGRES_DSN)")
        else:
            first_here = _first_on_this_computer(self._db_path)
            self._conn = SQLiteBackend(self._db_path)
            logger.info("KilnDB using SQLite backend (%s)", self._db_path)
            if first_here:
                _begin_record_of_own_models()

        self._write_lock = threading.Lock()
        self._audit_hmac_key_cache: bytes | None = None

        # Runs BEFORE the schema, unlike every other migration here, and the
        # order is load-bearing.  _ensure_schema indexes
        # print_dna(geometric_signature_v2), but its CREATE TABLE is an
        # IF NOT EXISTS: on a database that predates that column the old
        # table survives untouched and the index fails with "no such
        # column", taking the whole server down on startup.  This migration
        # is the thing that adds the column, so it cannot run after the
        # statement that needs it.  It no-ops on a fresh database.
        self._migrate_signature_v2()

        self._ensure_schema()
        self._migrate_agent_memory()
        self._migrate_print_outcomes()
        self._migrate_printer_materials()
        self._migrate_spools()
        self._migrate_machine_repairs()
        self._migrate_account_forgets()
        self._migrate_print_accounts()
        self._enforce_permissions()

    # ------------------------------------------------------------------
    # File permissions
    # ------------------------------------------------------------------

    def _migrate_agent_memory(self) -> None:
        """Add version and expires_at columns to existing agent_memory tables."""
        if self._is_postgres:
            # Postgres: query information_schema for existing columns.
            rows = self._conn.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_name = 'agent_memory'",
            ).fetchall()
            columns = {row[0] for row in rows}
        else:
            # SQLite: use PRAGMA table_info.
            columns = {row[1] for row in self._conn.execute("PRAGMA table_info(agent_memory)").fetchall()}
        if "version" not in columns:
            self._conn.execute("ALTER TABLE agent_memory ADD COLUMN version INTEGER NOT NULL DEFAULT 1")
        if "expires_at" not in columns:
            self._conn.execute("ALTER TABLE agent_memory ADD COLUMN expires_at REAL DEFAULT NULL")
        self._conn.commit()

    def _migrate_print_outcomes(self) -> None:
        """Add the determined_by and print_error columns to existing tables.

        ``determined_by`` records WHO settled the outcome: ``observed`` (a
        live Kiln process watched the terminal transition), ``inferred``
        (reconstructed from printer state on a later reconnect), or
        ``user_reported`` (a human told us).

        ``print_error`` is the raw firmware error code the print tripped.
        It is evidence, kept separate from ``failure_mode``, which is a
        verdict, so that later analysis can read the original code.  NULL
        for rows written before this column and for backends that report no
        such code.
        """
        if self._is_postgres:
            rows = self._conn.execute(
                "SELECT column_name, data_type FROM information_schema.columns "
                "WHERE table_name = 'print_outcomes'",
            ).fetchall()
            types = {row[0]: row[1] for row in rows}
        else:
            types = {
                row[1]: row[2]
                for row in self._conn.execute("PRAGMA table_info(print_outcomes)").fetchall()
            }
        columns = set(types)
        if "determined_by" not in columns:
            self._conn.execute("ALTER TABLE print_outcomes ADD COLUMN determined_by TEXT DEFAULT NULL")
        if "print_error" not in columns:
            self._conn.execute("ALTER TABLE print_outcomes ADD COLUMN print_error BIGINT DEFAULT NULL")
        # The identity of a print: WHICH version of WHICH design went to
        # WHICH machine with WHAT in the hotend.  Before these, a row said
        # a file printed on a printer label; every reader that learns per
        # version or per machine (A/B, regression, best-version, the fleet
        # rollup) had to be fed by hand, and was not.  All nullable: a print
        # of a foreign file has no version, an unidentifiable adapter no
        # fingerprint.  ``ended_at`` is the terminal edge (``created_at``
        # stays the START time); ``account_sync_id`` is the server row once
        # the ending is pushed to the person's account.
        for name, sql_type in self.PRINT_OUTCOME_IDENTITY_COLUMNS.items():
            if name not in columns:
                self._conn.execute(
                    f"ALTER TABLE print_outcomes ADD COLUMN {name} {sql_type} DEFAULT NULL"
                )
        # What the person's account last took for this row (see
        # ``outcomes_owed_to_account``): bookkeeping, never identity.
        if "account_pushed_state" not in columns:
            self._conn.execute(
                "ALTER TABLE print_outcomes ADD COLUMN account_pushed_state TEXT DEFAULT NULL"
            )
        # Who wrote ``notes``: ``person`` or ``agent`` (kiln.outcome_note).  A
        # row written before this column, or by a hook, carries a system
        # string with no label; only a labelled note goes to the account.
        if "note_by" not in columns:
            self._conn.execute("ALTER TABLE print_outcomes ADD COLUMN note_by TEXT DEFAULT NULL")
        # A job copied from the printer's own log carries that label.  Rows
        # copied under the label of a reconnect's reading are moved to it;
        # one a person has since answered for keeps their word.
        _relabel_printer_log_copies(self._conn, self.PRINTER_LOG_JOB_PREFIXES)
        # When the person was asked about this ending and had nothing to add
        # (``mark_ending_asked``): the row is not asked about again.
        if "stop_reason_asked" not in columns:
            self._conn.execute("ALTER TABLE print_outcomes ADD COLUMN stop_reason_asked REAL DEFAULT NULL")
        # The question a print that came out owes the person, as Kiln's
        # servers sent it with the print record's answer, and when it was
        # given (``kiln.after_print_question``).
        if "after_print_ask" not in columns:
            self._conn.execute("ALTER TABLE print_outcomes ADD COLUMN after_print_ask TEXT DEFAULT NULL")
        if "after_print_shown" not in columns:
            self._conn.execute("ALTER TABLE print_outcomes ADD COLUMN after_print_shown REAL DEFAULT NULL")
        # ``local`` for a print kept on this computer only (kiln.print_keeping):
        # nothing about it leaves this computer.  NULL is the account's way.
        if "kept" not in columns:
            self._conn.execute("ALTER TABLE print_outcomes ADD COLUMN kept TEXT DEFAULT NULL")
        # How long the print took against what the slicer said it would
        # (kiln.learned_print_time).  ``estimated_seconds`` is the slicer's
        # time for the file, read at the START Kiln sent; ``print_seconds``
        # is how long it really printed, written only from an ending Kiln
        # can vouch for (``_record_print_duration``'s watched-or-frozen
        # rule), never from a guess.  Kept on this computer: neither goes to
        # the account (``outcome_courier.account_row`` names its fields).
        for name in self.PRINT_TIME_COLUMNS:
            if name not in columns:
                self._conn.execute(
                    f"ALTER TABLE print_outcomes ADD COLUMN {name} REAL DEFAULT NULL"
                )
        # Which slicer made the file the start sent, as that file says it
        # (``kiln.gcode.slicer_made_by``): NULL when Kiln could not read the
        # file or it names no slicer.  Kept on this computer, like the times.
        for name in self.SLICER_COLUMNS:
            if name not in columns:
                self._conn.execute(
                    f"ALTER TABLE print_outcomes ADD COLUMN {name} TEXT DEFAULT NULL"
                )
        # Why a print did not run the way its file was sliced
        # (kiln.ran_as_sliced): a JSON list of {"kind", "seen_by"}.  NULL for a
        # print started before this column; ``[]`` once a start opened the
        # record and nothing has been seen yet.  Kept on this computer.
        for name in self.RAN_AS_SLICED_COLUMNS:
            if name not in columns:
                self._conn.execute(
                    f"ALTER TABLE print_outcomes ADD COLUMN {name} TEXT DEFAULT NULL"
                )
        # Which plate of the sent file the start printed (1 for a G-code
        # file): NULL for a print started before this column.  Read by the
        # live speed check for the print running now.  Kept on this computer.
        if "plate_number" not in columns:
            self._conn.execute("ALTER TABLE print_outcomes ADD COLUMN plate_number INTEGER DEFAULT NULL")
        # What a print ran with and how far it got (kiln.print_evidence):
        # each NULL when Kiln had no reading it could vouch for.
        for name, sql_type in self.PRINT_EVIDENCE_COLUMNS.items():
            if name not in columns:
                self._conn.execute(
                    f"ALTER TABLE print_outcomes ADD COLUMN {name} {sql_type} DEFAULT NULL"
                )
        # How much plastic the print used, as the file the start sent states
        # it (kiln.material_used): NULL for a print started before these
        # columns.  The account's copy carries the same four.
        for name, sql_type in self.MATERIAL_USE_COLUMNS.items():
            if name not in columns:
                self._conn.execute(
                    f"ALTER TABLE print_outcomes ADD COLUMN {name} {sql_type} DEFAULT NULL"
                )
        # What was said of the spools the print used, and what it was made
        # in (kiln.print_filaments): NULL for a print started before these
        # columns, or one nothing was said of.
        for name in self.SPOOL_COLUMNS:
            if name not in columns:
                self._conn.execute(
                    f"ALTER TABLE print_outcomes ADD COLUMN {name} TEXT DEFAULT NULL"
                )
        # Which part the printed file is a print of, as the start resolved
        # it (``kiln.print_lineage``): NULL for a print started before this
        # column, or a file Kiln could not see.  Kept on this computer.
        for name in self.PART_COLUMNS:
            if name not in columns:
                self._conn.execute(
                    f"ALTER TABLE print_outcomes ADD COLUMN {name} TEXT DEFAULT NULL"
                )
        # The start this print's ending ends, whether any plastic was laid
        # before it ended, whose account hears it, and which AI app asked for
        # it (:attr:`START_KEY_COLUMNS`): each NULL when not known.
        for name, sql_type in self.START_KEY_COLUMNS.items():
            if name not in columns:
                self._conn.execute(
                    f"ALTER TABLE print_outcomes ADD COLUMN {name} {sql_type} DEFAULT NULL"
                )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_print_outcomes_version ON print_outcomes(version_id)"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_print_outcomes_machine "
            "ON print_outcomes(machine_fingerprint)"
        )
        if types.get("print_error") == "integer":
            # Postgres only, and only for the few hours this column existed
            # as int4.  SQLite's INTEGER is already 64-bit; Postgres's tops
            # out at 2147483647, which every HMS family from 0x80 up
            # exceeds — an insert that would fail on somebody's printer
            # long after the code that chose the type was forgotten.
            self._conn.execute(
                "ALTER TABLE print_outcomes ALTER COLUMN print_error TYPE BIGINT"
            )
        self._conn.commit()

    def _migrate_printer_materials(self) -> None:
        """Add the determined_by column to existing printer_materials tables.

        Same vocabulary as ``print_outcomes`` (:attr:`VALID_DETERMINED_BY`),
        for the same reason: "a person told us PETG is loaded" and "the
        printer reported PETG" are different facts, and a row that cannot
        say which one it is gets read as the stronger of the two.  NULL means
        the row predates the column, which honestly reads as
        ``user_reported`` — ``set_material`` was the only writer this table
        has ever had.  It is never backfilled with a guess about a sensor.
        """
        if self._is_postgres:
            rows = self._conn.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'printer_materials'",
            ).fetchall()
            columns = {row[0] for row in rows}
        else:
            columns = {
                row[1]
                for row in self._conn.execute(
                    "PRAGMA table_info(printer_materials)"
                ).fetchall()
            }
        if "determined_by" not in columns:
            self._conn.execute(
                "ALTER TABLE printer_materials ADD COLUMN determined_by TEXT DEFAULT NULL"
            )
        self._conn.commit()

    #: The columns the account half of a printer's repair record adds: where
    #: a mark came from, its id on the account, and
    #: whether the account has taken it.  Bookkeeping, never identity.
    MACHINE_REPAIR_ACCOUNT_COLUMNS = {
        "origin": "TEXT",
        "account_source_id": "TEXT",
        "account_pushed": "INTEGER",
    }

    def _migrate_machine_repairs(self) -> None:
        """Add the account columns to an existing machine_repairs table.

        ``origin`` is ``here`` for a mark made on this computer and
        ``account`` for one brought down from the person's account (made on
        another computer, or on the web); ``account_source_id`` is the
        mark's id on the account, minted here once for a mark made here and
        carried as given for one brought down, so a mark is never absorbed
        twice; ``account_pushed`` says the account has taken a mark made
        here.  NULL ``origin`` predates the columns and reads as ``here``.
        """
        if self._is_postgres:
            rows = self._conn.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'machine_repairs'",
            ).fetchall()
            columns = {row[0] for row in rows}
        else:
            columns = {
                row[1] for row in self._conn.execute("PRAGMA table_info(machine_repairs)").fetchall()
            }
        for name, sql_type in self.MACHINE_REPAIR_ACCOUNT_COLUMNS.items():
            if name not in columns:
                self._conn.execute(
                    f"ALTER TABLE machine_repairs ADD COLUMN {name} {sql_type} DEFAULT NULL"
                )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_machine_repairs_account "
            "ON machine_repairs(account_source_id)"
        )
        self._conn.commit()

    def _migrate_spools(self) -> None:
        """Add the remaining_determined_by column to existing spools tables.

        The same vocabulary as the two columns above
        (:attr:`VALID_DETERMINED_BY`), about a different fact: who last set
        ``remaining_grams``.  NULL means the row predates the column, which
        honestly reads as ``user_reported`` -- until Kiln counted prints
        against a spool, the person adding it was the only writer the figure
        ever had.
        """
        if self._is_postgres:
            rows = self._conn.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'spools'",
            ).fetchall()
            columns = {row[0] for row in rows}
        else:
            columns = {
                row[1]
                for row in self._conn.execute("PRAGMA table_info(spools)").fetchall()
            }
        if "remaining_determined_by" not in columns:
            self._conn.execute(
                "ALTER TABLE spools ADD COLUMN remaining_determined_by TEXT DEFAULT NULL"
            )
        self._conn.commit()

    def _migrate_signature_v2(self) -> None:
        """Add geometric_signature_v2 to existing print_dna / community_prints.

        The v2 signature (kiln.print_dna) rides ALONGSIDE v1, never replaces
        it: pre-v2 rows keep matching through their v1 key, new rows carry
        both, and dual-key reads prefer v2.  NULL means "written before v2
        shipped (or the mesh was degenerate)" — it is never backfilled with a
        guess, because the source mesh may be gone.
        """
        for table in ("print_dna", "community_prints"):
            if self._is_postgres:
                rows = self._conn.execute(
                    "SELECT column_name FROM information_schema.columns "
                    f"WHERE table_name = '{table}'",
                ).fetchall()
                columns = {row[0] for row in rows}
            else:
                columns = {
                    row[1]
                    for row in self._conn.execute(
                        f"PRAGMA table_info({table})"
                    ).fetchall()
                }
            if not columns:
                # No columns means no table: a brand-new database, where
                # _ensure_schema is about to CREATE it with this column and
                # its index already in place.  There is nothing to migrate,
                # and ALTERing a table that does not exist yet would fail —
                # which is what a fresh install would hit now that this runs
                # BEFORE the schema is built.
                continue
            if "geometric_signature_v2" not in columns:
                self._conn.execute(
                    f"ALTER TABLE {table} ADD COLUMN geometric_signature_v2 TEXT DEFAULT NULL"
                )
                self._conn.execute(
                    f"CREATE INDEX IF NOT EXISTS idx_{table}_sig_v2 "
                    f"ON {table}(geometric_signature_v2)"
                )
        self._conn.commit()

    def _enforce_permissions(self) -> None:
        """Enforce restrictive file permissions on the data directory and DB.

        Sets the parent directory to mode ``0700`` and the database file to
        mode ``0600`` so that other users on a shared system cannot read
        printer credentials or job history.  Skipped on Windows where POSIX
        chmod semantics do not apply, and on Postgres where there is no
        local database file.
        """
        if sys.platform == "win32" or self._is_postgres:
            return

        db_dir = os.path.dirname(self._db_path)

        # --- Directory permissions ---
        try:
            dir_stat = os.stat(db_dir)
            dir_mode = stat.S_IMODE(dir_stat.st_mode)
            if dir_mode & 0o077:
                logger.warning(
                    "~/.kiln/ directory has overly permissive permissions "
                    "(mode %04o). Run 'chmod 700 ~/.kiln/' to fix.",
                    dir_mode,
                )
            os.chmod(db_dir, 0o700)
        except OSError as exc:
            logger.warning("Unable to set permissions on %s: %s", db_dir, exc)

        # --- Database file permissions ---
        try:
            file_stat = os.stat(self._db_path)
            file_mode = stat.S_IMODE(file_stat.st_mode)
            if file_mode & 0o077:
                logger.warning(
                    "Database file %s has overly permissive permissions (mode %04o). Fixing to 0600.",
                    self._db_path,
                    file_mode,
                )
            os.chmod(self._db_path, 0o600)
        except OSError as exc:
            logger.warning("Unable to set permissions on %s: %s", self._db_path, exc)

    # ------------------------------------------------------------------
    # Schema
    # ------------------------------------------------------------------

    def _ensure_schema(self) -> None:
        """Create tables if they do not already exist."""
        with self._write_lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    id              TEXT PRIMARY KEY,
                    file_name       TEXT NOT NULL,
                    printer_name    TEXT,
                    status          TEXT NOT NULL,
                    priority        INTEGER NOT NULL DEFAULT 0,
                    submitted_by    TEXT NOT NULL DEFAULT 'unknown',
                    submitted_at    REAL NOT NULL,
                    started_at      REAL,
                    completed_at    REAL,
                    error_message   TEXT
                );

                CREATE TABLE IF NOT EXISTS events (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_type      TEXT NOT NULL,
                    source          TEXT NOT NULL DEFAULT '',
                    data            TEXT NOT NULL DEFAULT '{}',
                    timestamp       REAL NOT NULL,
                    created_at      REAL DEFAULT (strftime('%s', 'now'))
                );

                CREATE TABLE IF NOT EXISTS printers (
                    name            TEXT PRIMARY KEY,
                    printer_type    TEXT NOT NULL,
                    host            TEXT NOT NULL,
                    api_key         TEXT,
                    registered_at   REAL NOT NULL,
                    last_seen       REAL
                );

                CREATE TABLE IF NOT EXISTS settings (
                    key             TEXT PRIMARY KEY,
                    value           TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS printer_materials (
                    printer_name    TEXT NOT NULL,
                    tool_index      INTEGER NOT NULL DEFAULT 0,
                    material_type   TEXT NOT NULL,
                    color           TEXT,
                    spool_id        TEXT,
                    loaded_at       REAL NOT NULL,
                    remaining_grams REAL,
                    determined_by   TEXT,
                    PRIMARY KEY (printer_name, tool_index)
                );

                CREATE TABLE IF NOT EXISTS spools (
                    id              TEXT PRIMARY KEY,
                    material_type   TEXT NOT NULL,
                    color           TEXT,
                    brand           TEXT,
                    weight_grams    REAL NOT NULL DEFAULT 1000.0,
                    remaining_grams REAL NOT NULL DEFAULT 1000.0,
                    cost_usd        REAL,
                    purchase_date   REAL,
                    notes           TEXT,
                    remaining_determined_by TEXT
                );

                CREATE TABLE IF NOT EXISTS spool_charges (
                    printer_name    TEXT PRIMARY KEY,
                    file_name       TEXT NOT NULL,
                    started_at      REAL NOT NULL,
                    state           TEXT NOT NULL DEFAULT 'open',
                    charges         TEXT NOT NULL DEFAULT '[]'
                );

                CREATE TABLE IF NOT EXISTS leveling_history (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    printer_name    TEXT NOT NULL,
                    triggered_by    TEXT NOT NULL DEFAULT 'manual',
                    started_at      REAL NOT NULL,
                    completed_at    REAL,
                    success         INTEGER DEFAULT 0,
                    mesh_data       TEXT,
                    trigger_reason  TEXT
                );

                CREATE TABLE IF NOT EXISTS sync_log (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    entity_type     TEXT NOT NULL,
                    entity_id       TEXT NOT NULL,
                    synced_at       REAL NOT NULL,
                    sync_direction  TEXT NOT NULL DEFAULT 'push',
                    status          TEXT NOT NULL DEFAULT 'success'
                );
                CREATE INDEX IF NOT EXISTS idx_sync_log_entity
                    ON sync_log(entity_type, entity_id);

                CREATE TABLE IF NOT EXISTS billing_charges (
                    id              TEXT PRIMARY KEY,
                    job_id          TEXT NOT NULL UNIQUE,
                    order_id        TEXT,
                    fee_amount      REAL NOT NULL,
                    fee_percent     REAL NOT NULL,
                    job_cost        REAL NOT NULL,
                    total_cost      REAL NOT NULL,
                    currency        TEXT NOT NULL DEFAULT 'USD',
                    waived          INTEGER NOT NULL DEFAULT 0,
                    waiver_reason   TEXT,
                    payment_id      TEXT,
                    payment_rail    TEXT,
                    payment_status  TEXT NOT NULL DEFAULT 'pending',
                    user_email      TEXT,
                    item_count      INTEGER NOT NULL DEFAULT 1,
                    created_at      REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_billing_charges_job
                    ON billing_charges(job_id);
                CREATE INDEX IF NOT EXISTS idx_billing_charges_created
                    ON billing_charges(created_at);

                CREATE TABLE IF NOT EXISTS payment_methods (
                    id              TEXT PRIMARY KEY,
                    user_id         TEXT NOT NULL,
                    rail            TEXT NOT NULL,
                    provider_ref    TEXT NOT NULL,
                    method_ref      TEXT,
                    label           TEXT,
                    is_default      INTEGER NOT NULL DEFAULT 0,
                    created_at      REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS payments (
                    id              TEXT PRIMARY KEY,
                    charge_id       TEXT NOT NULL,
                    provider_id     TEXT NOT NULL,
                    rail            TEXT NOT NULL,
                    amount          REAL NOT NULL,
                    currency        TEXT NOT NULL,
                    status          TEXT NOT NULL DEFAULT 'pending',
                    tx_hash         TEXT,
                    error           TEXT,
                    created_at      REAL NOT NULL,
                    updated_at      REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_payments_charge
                    ON payments(charge_id);

                CREATE TABLE IF NOT EXISTS print_history (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id          TEXT NOT NULL,
                    printer_name    TEXT NOT NULL,
                    file_name       TEXT,
                    status          TEXT NOT NULL,
                    duration_seconds REAL,
                    material_type   TEXT,
                    file_hash       TEXT,
                    slicer_profile  TEXT,
                    notes           TEXT,
                    agent_id        TEXT,
                    metadata        TEXT,
                    started_at      REAL,
                    completed_at    REAL,
                    created_at      REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_print_history_printer
                    ON print_history(printer_name);
                CREATE INDEX IF NOT EXISTS idx_print_history_status
                    ON print_history(status);

                CREATE TABLE IF NOT EXISTS agent_memory (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    agent_id        TEXT NOT NULL,
                    scope           TEXT NOT NULL,
                    key             TEXT NOT NULL,
                    value           TEXT NOT NULL,
                    created_at      REAL NOT NULL,
                    updated_at      REAL NOT NULL,
                    version         INTEGER NOT NULL DEFAULT 1,
                    expires_at      REAL DEFAULT NULL,
                    UNIQUE(agent_id, scope, key)
                );
                CREATE INDEX IF NOT EXISTS idx_agent_memory_agent
                    ON agent_memory(agent_id, scope);

                CREATE TABLE IF NOT EXISTS print_outcomes (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id          TEXT NOT NULL,
                    printer_name    TEXT NOT NULL,
                    file_name       TEXT,
                    file_hash       TEXT,
                    material_type   TEXT,
                    outcome         TEXT NOT NULL,
                    quality_grade   TEXT,
                    failure_mode    TEXT,
                    settings        TEXT,
                    environment     TEXT,
                    notes           TEXT,
                    agent_id        TEXT,
                    determined_by   TEXT,
                    print_error     BIGINT DEFAULT NULL,
                    created_at      REAL NOT NULL,
                    version_id          TEXT DEFAULT NULL,
                    design_id           TEXT DEFAULT NULL,
                    branch_id           TEXT DEFAULT NULL,
                    machine_fingerprint TEXT DEFAULT NULL,
                    printer_model       TEXT DEFAULT NULL,
                    nozzle_diameter_mm  REAL DEFAULT NULL,
                    ended_at            REAL DEFAULT NULL,
                    account_sync_id     TEXT DEFAULT NULL,
                    account_pushed_state TEXT DEFAULT NULL,
                    note_by             TEXT DEFAULT NULL,
                    stop_reason_asked   REAL DEFAULT NULL,
                    settings_code       TEXT DEFAULT NULL,
                    progress_at_end     REAL DEFAULT NULL,
                    layer_at_end        INTEGER DEFAULT NULL,
                    spool_id            TEXT DEFAULT NULL,
                    firmware_version    TEXT DEFAULT NULL,
                    experiment          TEXT DEFAULT NULL,
                    start_event_id      TEXT DEFAULT NULL,
                    reached_plastic     INTEGER DEFAULT NULL,
                    account_at_start    TEXT DEFAULT NULL,
                    account_sent_to     TEXT DEFAULT NULL,
                    asked_from          TEXT DEFAULT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_print_outcomes_printer
                    ON print_outcomes(printer_name);
                CREATE INDEX IF NOT EXISTS idx_print_outcomes_file
                    ON print_outcomes(file_hash);
                CREATE INDEX IF NOT EXISTS idx_print_outcomes_outcome
                    ON print_outcomes(outcome);
                CREATE UNIQUE INDEX IF NOT EXISTS idx_print_outcomes_job_id
                    ON print_outcomes(job_id);
                CREATE INDEX IF NOT EXISTS idx_print_outcomes_material
                    ON print_outcomes(material_type);

                CREATE TABLE IF NOT EXISTS safety_audit_log (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp       REAL NOT NULL,
                    tool_name       TEXT NOT NULL,
                    safety_level    TEXT NOT NULL,
                    action          TEXT NOT NULL,
                    agent_id        TEXT,
                    printer_name    TEXT,
                    details         TEXT,
                    created_at      REAL DEFAULT (strftime('%s', 'now'))
                );
                CREATE INDEX IF NOT EXISTS idx_audit_tool
                    ON safety_audit_log(tool_name);
                CREATE INDEX IF NOT EXISTS idx_audit_action
                    ON safety_audit_log(action);
                CREATE INDEX IF NOT EXISTS idx_audit_time
                    ON safety_audit_log(timestamp);

                CREATE TABLE IF NOT EXISTS model_cache (
                    cache_id        TEXT PRIMARY KEY,
                    file_name       TEXT NOT NULL,
                    file_path       TEXT NOT NULL,
                    file_hash       TEXT NOT NULL,
                    file_size_bytes INTEGER NOT NULL,
                    source          TEXT NOT NULL,
                    source_id       TEXT,
                    prompt          TEXT,
                    tags            TEXT,
                    dimensions      TEXT,
                    print_count     INTEGER DEFAULT 0,
                    last_printed_at REAL,
                    created_at      REAL NOT NULL,
                    metadata        TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_model_cache_hash
                    ON model_cache(file_hash);
                CREATE INDEX IF NOT EXISTS idx_model_cache_source
                    ON model_cache(source);

                CREATE TABLE IF NOT EXISTS fulfillment_orders (
                    id              TEXT PRIMARY KEY,
                    order_id        TEXT NOT NULL UNIQUE,
                    provider        TEXT NOT NULL,
                    status          TEXT NOT NULL DEFAULT 'submitted',
                    file_path       TEXT NOT NULL,
                    material_id     TEXT NOT NULL,
                    quantity        INTEGER NOT NULL DEFAULT 1,
                    total_price     REAL NOT NULL DEFAULT 0.0,
                    currency        TEXT NOT NULL DEFAULT 'USD',
                    shipping_address TEXT,
                    tracking_url    TEXT,
                    tracking_number TEXT,
                    quote_id        TEXT,
                    notes           TEXT,
                    created_at      REAL NOT NULL,
                    updated_at      REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_fulfillment_orders_order
                    ON fulfillment_orders(order_id);
                CREATE INDEX IF NOT EXISTS idx_fulfillment_orders_status
                    ON fulfillment_orders(status);
                CREATE INDEX IF NOT EXISTS idx_fulfillment_orders_provider
                    ON fulfillment_orders(provider);

                CREATE TABLE IF NOT EXISTS snapshots (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id          TEXT,
                    printer_name    TEXT NOT NULL,
                    phase           TEXT NOT NULL DEFAULT 'unknown',
                    image_path      TEXT NOT NULL,
                    image_size_bytes INTEGER,
                    analysis         TEXT,
                    agent_notes      TEXT,
                    confidence       REAL,
                    completion_pct   REAL,
                    created_at       REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_snapshots_job
                    ON snapshots(job_id);
                CREATE INDEX IF NOT EXISTS idx_snapshots_printer
                    ON snapshots(printer_name);
                CREATE INDEX IF NOT EXISTS idx_snapshots_phase
                    ON snapshots(phase);

                CREATE TABLE IF NOT EXISTS published_models (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    file_hash       TEXT NOT NULL,
                    marketplace     TEXT NOT NULL,
                    listing_id      TEXT,
                    listing_url     TEXT,
                    title           TEXT NOT NULL,
                    published_at    REAL NOT NULL,
                    certificate     TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_published_models_hash
                    ON published_models(file_hash);
                CREATE INDEX IF NOT EXISTS idx_published_models_marketplace
                    ON published_models(marketplace);

                CREATE TABLE IF NOT EXISTS revenue (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    model_id        TEXT NOT NULL,
                    marketplace     TEXT NOT NULL,
                    amount_usd      REAL NOT NULL,
                    currency        TEXT DEFAULT 'USD',
                    transaction_type TEXT NOT NULL,
                    description     TEXT,
                    timestamp       REAL NOT NULL,
                    platform_fee_usd REAL DEFAULT 0.0,
                    creator_net_usd  REAL DEFAULT 0.0
                );
                CREATE INDEX IF NOT EXISTS idx_revenue_model
                    ON revenue(model_id);
                CREATE INDEX IF NOT EXISTS idx_revenue_marketplace
                    ON revenue(marketplace);
                CREATE INDEX IF NOT EXISTS idx_revenue_timestamp
                    ON revenue(timestamp);

                CREATE TABLE IF NOT EXISTS print_service_orders (
                    id              TEXT PRIMARY KEY,
                    status          TEXT NOT NULL,
                    request         TEXT NOT NULL,
                    model_path      TEXT,
                    material        TEXT,
                    provider        TEXT,
                    printer_name    TEXT,
                    tracking_url    TEXT,
                    cost_usd        REAL DEFAULT 0,
                    created_at      REAL NOT NULL,
                    updated_at      REAL NOT NULL,
                    steps_completed TEXT,
                    current_step    TEXT,
                    error           TEXT,
                    callback_url    TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_print_service_orders_status
                    ON print_service_orders(status);
                CREATE INDEX IF NOT EXISTS idx_print_service_orders_created
                    ON print_service_orders(created_at);

                CREATE TABLE IF NOT EXISTS print_dna (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    file_hash       TEXT NOT NULL,
                    geometric_signature TEXT NOT NULL,
                    geometric_signature_v2 TEXT DEFAULT NULL,
                    triangle_count  INTEGER,
                    bounding_box    TEXT,
                    surface_area    REAL,
                    volume          REAL,
                    overhang_ratio  REAL,
                    complexity_score REAL,
                    printer_model   TEXT,
                    material        TEXT,
                    settings        TEXT,
                    outcome         TEXT NOT NULL,
                    quality_grade   TEXT DEFAULT 'B',
                    failure_mode    TEXT,
                    print_time_seconds INTEGER DEFAULT 0,
                    timestamp       REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_print_dna_file_hash
                    ON print_dna(file_hash);
                CREATE INDEX IF NOT EXISTS idx_print_dna_geometric_sig
                    ON print_dna(geometric_signature);
                CREATE INDEX IF NOT EXISTS idx_print_dna_sig_v2
                    ON print_dna(geometric_signature_v2);
                CREATE INDEX IF NOT EXISTS idx_print_dna_outcome
                    ON print_dna(outcome);
                CREATE INDEX IF NOT EXISTS idx_print_dna_printer
                    ON print_dna(printer_model);

                CREATE TABLE IF NOT EXISTS community_prints (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    geometric_signature TEXT NOT NULL,
                    geometric_signature_v2 TEXT DEFAULT NULL,
                    printer_model   TEXT NOT NULL,
                    material        TEXT NOT NULL,
                    settings_hash   TEXT,
                    settings        TEXT,
                    outcome         TEXT NOT NULL,
                    quality_grade   TEXT DEFAULT 'B',
                    failure_mode    TEXT,
                    print_time_seconds INTEGER DEFAULT 0,
                    region          TEXT DEFAULT 'anonymous',
                    timestamp       REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_community_prints_sig
                    ON community_prints(geometric_signature);
                CREATE INDEX IF NOT EXISTS idx_community_prints_sig_v2
                    ON community_prints(geometric_signature_v2);
                CREATE INDEX IF NOT EXISTS idx_community_prints_printer
                    ON community_prints(printer_model);
                CREATE INDEX IF NOT EXISTS idx_community_prints_material
                    ON community_prints(material);
                CREATE INDEX IF NOT EXISTS idx_community_prints_outcome
                    ON community_prints(outcome);

                CREATE TABLE IF NOT EXISTS failure_records (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id          TEXT,
                    printer_name    TEXT,
                    failure_type    TEXT NOT NULL,
                    confidence      REAL,
                    progress_at_failure REAL,
                    recovery_action TEXT,
                    settings_adjustments TEXT,
                    evidence        TEXT,
                    resolved        BOOLEAN DEFAULT 0,
                    timestamp       REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_failure_records_printer
                    ON failure_records(printer_name);
                CREATE INDEX IF NOT EXISTS idx_failure_records_type
                    ON failure_records(failure_type);

                CREATE TABLE IF NOT EXISTS split_plans (
                    id              TEXT PRIMARY KEY,
                    original_file   TEXT,
                    split_type      TEXT NOT NULL,
                    parts           TEXT NOT NULL,
                    total_printers  INTEGER,
                    created_at      REAL NOT NULL,
                    status          TEXT DEFAULT 'pending'
                );

                CREATE TABLE IF NOT EXISTS feedback_loops (
                    model_id        TEXT PRIMARY KEY,
                    original_prompt TEXT NOT NULL,
                    iterations      TEXT NOT NULL,
                    current_iteration INTEGER DEFAULT 0,
                    resolved        BOOLEAN DEFAULT 0,
                    best_iteration  INTEGER,
                    created_at      REAL NOT NULL,
                    updated_at      REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS machine_repairs (
                    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                    machine_fingerprint TEXT NOT NULL,
                    printer_name        TEXT NOT NULL,
                    status              TEXT NOT NULL,
                    kind                TEXT,
                    note                TEXT,
                    marked_at           REAL NOT NULL,
                    created_at          REAL NOT NULL,
                    determined_by       TEXT NOT NULL DEFAULT 'user_reported'
                );
                CREATE INDEX IF NOT EXISTS idx_machine_repairs_machine
                    ON machine_repairs(machine_fingerprint);

                CREATE TABLE IF NOT EXISTS printer_checkins (
                    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                    machine_fingerprint TEXT NOT NULL,
                    printer_name        TEXT NOT NULL,
                    episode             TEXT NOT NULL,
                    about               TEXT,
                    question            TEXT NOT NULL,
                    asked_job_id        TEXT DEFAULT NULL,
                    shown_job_id        TEXT DEFAULT NULL,
                    shown_at            REAL DEFAULT NULL,
                    received_at         REAL NOT NULL,
                    answer              TEXT DEFAULT NULL,
                    answered_at         REAL DEFAULT NULL,
                    UNIQUE(machine_fingerprint, episode)
                );
                CREATE INDEX IF NOT EXISTS idx_printer_checkins_machine
                    ON printer_checkins(machine_fingerprint);

                CREATE TABLE IF NOT EXISTS printer_renames (
                    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                    old_name            TEXT NOT NULL,
                    new_name            TEXT NOT NULL,
                    machine_fingerprint TEXT NOT NULL DEFAULT '',
                    renamed_at          REAL NOT NULL,
                    source              TEXT NOT NULL DEFAULT 'person'
                );
                CREATE INDEX IF NOT EXISTS idx_printer_renames_new
                    ON printer_renames(new_name);

                CREATE TABLE IF NOT EXISTS account_forgets (
                    kind    TEXT NOT NULL,
                    item_id TEXT NOT NULL,
                    account TEXT NOT NULL,
                    nonce   TEXT NOT NULL,
                    PRIMARY KEY (kind, item_id, account)
                );
                """
            )

            # Add hmac_signature column to safety_audit_log if missing.
            # sqlite3.OperationalError on SQLite, various DB errors on
            # Postgres -- column already exists in both cases.
            with contextlib.suppress(sqlite3.OperationalError, Exception):
                self._conn.execute("ALTER TABLE safety_audit_log ADD COLUMN hmac_signature TEXT")

            # Add session_id column to safety_audit_log if missing.
            with contextlib.suppress(sqlite3.OperationalError, Exception):
                self._conn.execute("ALTER TABLE safety_audit_log ADD COLUMN session_id TEXT")
            with contextlib.suppress(sqlite3.OperationalError, Exception):
                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_audit_session ON safety_audit_log(session_id)"
                )

            # Add prev_hash column for tamper-evident hash chain.
            with contextlib.suppress(sqlite3.OperationalError, Exception):
                self._conn.execute(
                    "ALTER TABLE safety_audit_log ADD COLUMN prev_hash TEXT DEFAULT ''"
                )

            # Add user_email column to billing_charges if missing (added for
            # per-user free-tier tracking in the fulfillment proxy).
            with contextlib.suppress(sqlite3.OperationalError, Exception):
                self._conn.execute("ALTER TABLE billing_charges ADD COLUMN user_email TEXT")
            with contextlib.suppress(sqlite3.OperationalError, Exception):
                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_billing_charges_user ON billing_charges(user_email)"
                )
            # Count manufactured items, not just checkout rows, for
            # fulfillment free-tier enforcement.  Existing rows represent
            # one item unless a newer caller records a larger quantity.
            with contextlib.suppress(sqlite3.OperationalError, Exception):
                self._conn.execute(
                    "ALTER TABLE billing_charges ADD COLUMN item_count INTEGER NOT NULL DEFAULT 1"
                )

            self._conn.commit()

    # ------------------------------------------------------------------
    # Jobs
    # ------------------------------------------------------------------

    def save_job(self, job_dict: dict[str, Any]) -> None:
        """Insert or replace a job record.

        The dict must contain at least ``id``, ``file_name``, ``status``,
        and ``submitted_at``.
        """
        with self._write_lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO jobs
                    (id, file_name, printer_name, status, priority,
                     submitted_by, submitted_at, started_at, completed_at,
                     error_message)
                VALUES
                    (:id, :file_name, :printer_name, :status, :priority,
                     :submitted_by, :submitted_at, :started_at, :completed_at,
                     :error_message)
                """,
                {
                    "id": job_dict["id"],
                    "file_name": job_dict["file_name"],
                    "printer_name": job_dict.get("printer_name"),
                    "status": job_dict["status"],
                    "priority": job_dict.get("priority", 0),
                    "submitted_by": job_dict.get("submitted_by", "unknown"),
                    "submitted_at": job_dict["submitted_at"],
                    "started_at": job_dict.get("started_at"),
                    "completed_at": job_dict.get("completed_at"),
                    "error_message": job_dict.get("error_message"),
                },
            )
            self._conn.commit()

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        """Fetch a single job by ID, or ``None`` if not found."""
        row = self._conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            return None
        return dict(row)

    def list_jobs(
        self,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Return jobs ordered by priority DESC then submitted_at ASC.

        Args:
            status: Filter by status string, or ``None`` for all.
            limit: Maximum rows to return.
        """
        if status is not None:
            rows = self._conn.execute(
                "SELECT * FROM jobs WHERE status = ? ORDER BY priority DESC, submitted_at ASC LIMIT ?",
                (status, limit),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM jobs ORDER BY priority DESC, submitted_at ASC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Events
    # ------------------------------------------------------------------

    def log_event(
        self,
        event_type: str,
        data: dict[str, Any],
        source: str = "",
        timestamp: float | None = None,
    ) -> int:
        """Insert an event and return the row id."""
        ts = timestamp if timestamp is not None else time.time()
        with self._write_lock:
            cur = self._conn.execute(
                """
                INSERT INTO events (event_type, source, data, timestamp)
                VALUES (?, ?, ?, ?)
                """,
                (event_type, source, json.dumps(data), ts),
            )
            self._conn.commit()
            return cur.lastrowid  # type: ignore[return-value]

    def recent_events(
        self,
        event_type: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Return recent events, newest first.

        The ``data`` column is deserialised from JSON back into a dict.
        """
        if event_type is not None:
            rows = self._conn.execute(
                "SELECT * FROM events WHERE event_type = ? ORDER BY id DESC LIMIT ?",
                (event_type, limit),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM events ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()

        results: list[dict[str, Any]] = []
        for row in rows:
            d = dict(row)
            d["data"] = json.loads(d["data"])
            results.append(d)
        return results

    # ------------------------------------------------------------------
    # Printers
    # ------------------------------------------------------------------

    def save_printer(
        self,
        name: str,
        printer_type: str,
        host: str,
        api_key: str | None = None,
    ) -> None:
        """Insert or replace a printer record."""
        now = time.time()
        with self._write_lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO printers
                    (name, printer_type, host, api_key, registered_at, last_seen)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (name, printer_type, host, api_key, now, now),
            )
            self._conn.commit()

    def list_printers(self) -> list[dict[str, Any]]:
        """Return all registered printers."""
        rows = self._conn.execute("SELECT * FROM printers ORDER BY name").fetchall()
        return [dict(r) for r in rows]

    def remove_printer(self, name: str) -> bool:
        """Delete a printer by name.  Returns ``True`` if a row was deleted."""
        with self._write_lock:
            cur = self._conn.execute("DELETE FROM printers WHERE name = ?", (name,))
            self._conn.commit()
            return cur.rowcount > 0

    #: Every table that files a row under the printer's NAME, and its column.
    #: A rename moves these rows; a table keyed by the machine's fingerprint
    #: (``machine_repairs`` carries both and keeps its label current here)
    #: needs nothing else.  ``safety_audit_log`` is deliberately absent: it is
    #: a hash-chained audit trail and says the name a thing had at the time.
    PRINTER_NAME_TABLES: tuple[tuple[str, str], ...] = (
        ("printers", "name"),
        ("jobs", "printer_name"),
        ("printer_materials", "printer_name"),
        ("spool_charges", "printer_name"),
        ("leveling_history", "printer_name"),
        ("print_history", "printer_name"),
        ("print_outcomes", "printer_name"),
        ("snapshots", "printer_name"),
        ("print_service_orders", "printer_name"),
        ("failure_records", "printer_name"),
        ("machine_repairs", "printer_name"),
    )

    #: ``settings`` keys that end in the printer's name (``prefix<name>``).
    PRINTER_NAME_SETTING_PREFIXES: tuple[str, ...] = ("leveling_policy:", "leveling_prints:", "cancel_intent:")

    def rows_under_printer_name(self, name: str) -> dict[str, int]:
        """How many rows each name-keyed table holds under *name*, in any
        case: every door matches printer names case-insensitively."""
        counts: dict[str, int] = {}
        for table, column in self.PRINTER_NAME_TABLES:
            row = self._conn.execute(
                f"SELECT COUNT(*) AS cnt FROM {table} WHERE lower({column}) = lower(?)", (name,)
            ).fetchone()
            counts[table] = int(dict(row)["cnt"]) if row else 0
        for prefix in self.PRINTER_NAME_SETTING_PREFIXES:
            row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM settings WHERE lower(key) = lower(?)", (f"{prefix}{name}",)
            ).fetchone()
            counts[f"settings:{prefix.rstrip(':')}"] = int(dict(row)["cnt"]) if row else 0
        return counts

    def rename_printer_records(
        self,
        old_name: str,
        new_name: str,
        *,
        machine_fingerprint: str = "",
        source: str = "person",
    ) -> dict[str, int]:
        """Move every row filed under *old_name* to *new_name*, and record the
        rename, in ONE transaction: either every table moved and the ledger
        row is written, or nothing changed.

        Refuses (``ValueError``) when a name-keyed table already holds rows
        under *new_name*: two printers' histories would merge, and a merge
        is not a rename.  Returns ``{table: rows moved}``.
        """
        if not old_name or not new_name or old_name == new_name:
            raise ValueError("a rename needs two different names")
        with self._write_lock:
            # A case-only rename moves the printer's own rows; nothing can merge.
            taken = (
                {}
                if new_name.lower() == old_name.lower()
                else {t: n for t, n in self.rows_under_printer_name(new_name).items() if n}
            )
            if taken:
                raise ValueError(
                    f"{new_name!r} already has records ({', '.join(sorted(taken))}); "
                    "renaming onto it would merge two printers' histories"
                )
            moved: dict[str, int] = {}
            try:
                self._conn.execute("BEGIN")
                for table, column in self.PRINTER_NAME_TABLES:
                    cur = self._conn.execute(
                        f"UPDATE {table} SET {column} = ? WHERE {column} = ?", (new_name, old_name)
                    )
                    moved[table] = int(cur.rowcount or 0)
                for prefix in self.PRINTER_NAME_SETTING_PREFIXES:
                    cur = self._conn.execute(
                        "UPDATE settings SET key = ? WHERE key = ?", (f"{prefix}{new_name}", f"{prefix}{old_name}")
                    )
                    moved[f"settings:{prefix.rstrip(':')}"] = int(cur.rowcount or 0)
                self._conn.execute(
                    """
                    INSERT INTO printer_renames
                        (old_name, new_name, machine_fingerprint, renamed_at, source)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (old_name, new_name, machine_fingerprint or "", time.time(), source),
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return moved

    def undo_printer_rename(self, old_name: str, new_name: str) -> dict[str, int]:
        """Put a rename back: rows under *new_name* return to *old_name* and
        the ledger row for this rename is removed, in one transaction.  For
        the rename door's own recovery when a later step fails; never a
        second rename, so it leaves no ledger entry of its own."""
        with self._write_lock:
            moved: dict[str, int] = {}
            try:
                self._conn.execute("BEGIN")
                for table, column in self.PRINTER_NAME_TABLES:
                    cur = self._conn.execute(
                        f"UPDATE {table} SET {column} = ? WHERE {column} = ?", (old_name, new_name)
                    )
                    moved[table] = int(cur.rowcount or 0)
                for prefix in self.PRINTER_NAME_SETTING_PREFIXES:
                    self._conn.execute(
                        "UPDATE settings SET key = ? WHERE key = ?", (f"{prefix}{old_name}", f"{prefix}{new_name}")
                    )
                self._conn.execute(
                    "DELETE FROM printer_renames WHERE id = ("
                    "SELECT id FROM printer_renames WHERE old_name = ? AND new_name = ? "
                    "ORDER BY id DESC LIMIT 1)",
                    (old_name, new_name),
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return moved

    def printer_renames(self, name: str) -> list[dict[str, Any]]:
        """The names *name* has had, oldest first: every rename that ended at
        *name*, following the chain back through earlier names."""
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        current = name
        while current and current not in seen:
            seen.add(current)
            row = self._conn.execute(
                "SELECT old_name, new_name, machine_fingerprint, renamed_at, source "
                "FROM printer_renames WHERE new_name = ? ORDER BY id DESC LIMIT 1",
                (current,),
            ).fetchone()
            if row is None:
                break
            out.append(dict(row))
            current = str(dict(row)["old_name"])
        out.reverse()
        return out

    # ------------------------------------------------------------------
    # Settings
    # ------------------------------------------------------------------

    def get_setting(
        self,
        key: str,
        default: str | None = None,
    ) -> str | None:
        """Retrieve a setting value by key, or *default* if missing."""
        row = self._conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        if row is None:
            return default
        return row["value"]

    def set_setting(self, key: str, value: str) -> None:
        """Create or update a setting."""
        with self._write_lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
                (key, value),
            )
            self._conn.commit()

    # ------------------------------------------------------------------
    # Materials
    # ------------------------------------------------------------------

    def save_material(
        self,
        printer_name: str,
        tool_index: int,
        material_type: str,
        color: str | None = None,
        spool_id: str | None = None,
        remaining_grams: float | None = None,
        determined_by: str | None = None,
    ) -> None:
        """Insert or replace a loaded material record.

        ``determined_by`` records WHO decided this material — see
        :attr:`VALID_DETERMINED_BY` and :meth:`_migrate_printer_materials`.
        ``None`` stores NULL, which readers take as ``user_reported``.
        """
        if determined_by and determined_by not in self.VALID_DETERMINED_BY:
            raise ValueError(
                f"Invalid determined_by {determined_by!r}. "
                f"Must be one of: {_listed(sorted(self.VALID_DETERMINED_BY))}"
            )
        with self._write_lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO printer_materials
                    (printer_name, tool_index, material_type, color,
                     spool_id, loaded_at, remaining_grams, determined_by)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    printer_name,
                    tool_index,
                    material_type,
                    color,
                    spool_id,
                    time.time(),
                    remaining_grams,
                    determined_by,
                ),
            )
            self._conn.commit()

    def get_material(
        self,
        printer_name: str,
        tool_index: int = 0,
    ) -> dict[str, Any] | None:
        """Fetch material loaded in a specific tool slot."""
        row = self._conn.execute(
            "SELECT * FROM printer_materials WHERE printer_name = ? AND tool_index = ?",
            (printer_name, tool_index),
        ).fetchone()
        return dict(row) if row else None

    def list_materials(self, printer_name: str) -> list[dict[str, Any]]:
        """Return all material slots for a printer."""
        rows = self._conn.execute(
            "SELECT * FROM printer_materials WHERE printer_name = ? ORDER BY tool_index",
            (printer_name,),
        ).fetchall()
        return [dict(r) for r in rows]

    def update_material_remaining(
        self,
        printer_name: str,
        tool_index: int,
        remaining_grams: float,
    ) -> None:
        """Update remaining grams for a loaded material."""
        with self._write_lock:
            self._conn.execute(
                "UPDATE printer_materials SET remaining_grams = ? WHERE printer_name = ? AND tool_index = ?",
                (remaining_grams, printer_name, tool_index),
            )
            self._conn.commit()

    # ------------------------------------------------------------------
    # Spools
    # ------------------------------------------------------------------

    def save_spool(self, spool: dict[str, Any]) -> None:
        """Insert or replace a spool record."""
        with self._write_lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO spools
                    (id, material_type, color, brand, weight_grams,
                     remaining_grams, cost_usd, purchase_date, notes,
                     remaining_determined_by)
                VALUES (:id, :material_type, :color, :brand, :weight_grams,
                        :remaining_grams, :cost_usd, :purchase_date, :notes,
                        :remaining_determined_by)
                """,
                {
                    "id": spool["id"],
                    "material_type": spool["material_type"],
                    "color": spool.get("color"),
                    "brand": spool.get("brand"),
                    "weight_grams": spool.get("weight_grams", 1000.0),
                    "remaining_grams": spool.get("remaining_grams", 1000.0),
                    "cost_usd": spool.get("cost_usd"),
                    "purchase_date": spool.get("purchase_date"),
                    "notes": spool.get("notes", ""),
                    "remaining_determined_by": spool.get("remaining_determined_by"),
                },
            )
            self._conn.commit()

    def get_spool(self, spool_id: str) -> dict[str, Any] | None:
        """Fetch a spool by ID."""
        row = self._conn.execute("SELECT * FROM spools WHERE id = ?", (spool_id,)).fetchone()
        return dict(row) if row else None

    def list_spools(self) -> list[dict[str, Any]]:
        """Return all spools."""
        rows = self._conn.execute("SELECT * FROM spools ORDER BY material_type, color").fetchall()
        return [dict(r) for r in rows]

    def remove_spool(self, spool_id: str) -> bool:
        """Delete a spool.  Returns ``True`` if a row was deleted."""
        with self._write_lock:
            cur = self._conn.execute("DELETE FROM spools WHERE id = ?", (spool_id,))
            self._conn.commit()
            return cur.rowcount > 0

    def update_spool_remaining(
        self,
        spool_id: str,
        remaining_grams: float,
        determined_by: str | None = None,
    ) -> None:
        """Update remaining grams for a spool.

        ``determined_by`` records who set the figure -- see
        :attr:`VALID_DETERMINED_BY` and :meth:`_migrate_spools`.  ``None``
        leaves the stored provenance as it is.
        """
        if determined_by and determined_by not in self.VALID_DETERMINED_BY:
            raise ValueError(
                f"Invalid determined_by {determined_by!r}. "
                f"Must be one of: {_listed(sorted(self.VALID_DETERMINED_BY))}"
            )
        with self._write_lock:
            if determined_by:
                self._conn.execute(
                    "UPDATE spools SET remaining_grams = ?, remaining_determined_by = ? WHERE id = ?",
                    (remaining_grams, determined_by, spool_id),
                )
            else:
                self._conn.execute(
                    "UPDATE spools SET remaining_grams = ? WHERE id = ?",
                    (remaining_grams, spool_id),
                )
            self._conn.commit()

    # ------------------------------------------------------------------
    # Spool charges: what the print Kiln last started on a printer took
    # ------------------------------------------------------------------

    def save_spool_charge(
        self,
        printer_name: str,
        file_name: str,
        charges: list[dict[str, Any]],
        *,
        state: str = "open",
        started_at: float | None = None,
    ) -> None:
        """Remember what a print Kiln started took from which spools.

        One row per printer: a new start on the same printer replaces the
        last one, because only the print that is running can be given
        anything back.  ``state`` and the shape of ``charges`` belong to
        :mod:`kiln.spool_usage`, the only reader.  ``started_at`` is kept
        when a row is saved again for the same print.
        """
        with self._write_lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO spool_charges
                    (printer_name, file_name, started_at, state, charges)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    printer_name,
                    file_name,
                    time.time() if started_at is None else started_at,
                    state,
                    json.dumps(charges),
                ),
            )
            self._conn.commit()

    def get_spool_charge(self, printer_name: str) -> dict[str, Any] | None:
        """The charge remembered for *printer_name*, or ``None``."""
        row = self._conn.execute(
            "SELECT * FROM spool_charges WHERE printer_name = ?",
            (printer_name,),
        ).fetchone()
        if not row:
            return None
        out = dict(row)
        try:
            charges = json.loads(out.get("charges") or "[]")
        except (TypeError, ValueError):
            charges = []
        out["charges"] = charges if isinstance(charges, list) else []
        return out

    def clear_spool_charge(self, printer_name: str) -> None:
        """Forget the charge remembered for *printer_name*."""
        with self._write_lock:
            self._conn.execute(
                "DELETE FROM spool_charges WHERE printer_name = ?",
                (printer_name,),
            )
            self._conn.commit()

    # ------------------------------------------------------------------
    # Leveling history
    # ------------------------------------------------------------------

    def save_leveling(self, record: dict[str, Any]) -> int:
        """Insert a leveling record and return the row id."""
        with self._write_lock:
            cur = self._conn.execute(
                """
                INSERT INTO leveling_history
                    (printer_name, triggered_by, started_at, completed_at,
                     success, mesh_data, trigger_reason)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record["printer_name"],
                    record.get("triggered_by", "manual"),
                    record["started_at"],
                    record.get("completed_at"),
                    1 if record.get("success") else 0,
                    json.dumps(record["mesh_data"]) if record.get("mesh_data") else None,
                    record.get("trigger_reason"),
                ),
            )
            self._conn.commit()
            return cur.lastrowid  # type: ignore[return-value]

    def last_leveling(self, printer_name: str, *, leveled_only: bool = False) -> dict[str, Any] | None:
        """Return the most recent leveling record for a printer.

        ``leveled_only`` skips the runs that did not level the bed.
        """
        only = " AND success = 1" if leveled_only else ""
        row = self._conn.execute(
            f"SELECT * FROM leveling_history WHERE printer_name = ?{only} ORDER BY started_at DESC LIMIT 1",  # noqa: S608 -- fixed text
            (printer_name,),
        ).fetchone()
        if row is None:
            return None
        d = dict(row)
        if d.get("mesh_data"):
            d["mesh_data"] = json.loads(d["mesh_data"])
        return d

    def leveling_count_since(self, printer_name: str, since: float) -> int:
        """Count leveling events for a printer since a timestamp."""
        row = self._conn.execute(
            "SELECT COUNT(*) AS cnt FROM leveling_history WHERE printer_name = ? AND started_at >= ?",
            (printer_name, since),
        ).fetchone()
        return row["cnt"] if row else 0

    # ------------------------------------------------------------------
    # Sync log
    # ------------------------------------------------------------------

    def log_sync(
        self,
        entity_type: str,
        entity_id: str,
        direction: str = "push",
        status: str = "success",
    ) -> None:
        """Record a sync operation."""
        with self._write_lock:
            self._conn.execute(
                """
                INSERT INTO sync_log (entity_type, entity_id, synced_at,
                                      sync_direction, status)
                VALUES (?, ?, ?, ?, ?)
                """,
                (entity_type, entity_id, time.time(), direction, status),
            )
            self._conn.commit()

    def get_unsynced_jobs(self, since: float) -> list[dict[str, Any]]:
        """Return jobs submitted after *since* that have not been synced."""
        rows = self._conn.execute(
            """
            SELECT j.* FROM jobs j
            WHERE j.submitted_at > ?
              AND j.id NOT IN (
                  SELECT entity_id FROM sync_log
                  WHERE entity_type = 'job' AND status = 'success'
              )
            ORDER BY j.submitted_at ASC
            """,
            (since,),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_unsynced_events(self, since: float) -> list[dict[str, Any]]:
        """Return events logged after *since* that have not been synced."""
        rows = self._conn.execute(
            """
            SELECT e.* FROM events e
            WHERE e.timestamp > ?
              AND CAST(e.id AS TEXT) NOT IN (
                  SELECT entity_id FROM sync_log
                  WHERE entity_type = 'event' AND status = 'success'
              )
            ORDER BY e.id ASC
            """,
            (since,),
        ).fetchall()
        results: list[dict[str, Any]] = []
        for row in rows:
            d = dict(row)
            d["data"] = json.loads(d["data"])
            results.append(d)
        return results

    def mark_synced(self, entity_type: str, entity_ids: list[str]) -> None:
        """Mark entities as synced."""
        with self._write_lock:
            now = time.time()
            for eid in entity_ids:
                self._conn.execute(
                    """
                    INSERT INTO sync_log (entity_type, entity_id, synced_at,
                                          sync_direction, status)
                    VALUES (?, ?, ?, 'push', 'success')
                    """,
                    (entity_type, eid, now),
                )
            self._conn.commit()

    # ------------------------------------------------------------------
    # Billing charges
    # ------------------------------------------------------------------

    def save_billing_charge(self, charge: dict[str, Any]) -> None:
        """Insert a billing charge record, ignoring duplicates on job_id."""
        with self._write_lock:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO billing_charges
                    (id, job_id, order_id, fee_amount, fee_percent,
                     job_cost, total_cost, currency, waived, waiver_reason,
                     payment_id, payment_rail, payment_status, user_email,
                     item_count, created_at)
                VALUES (:id, :job_id, :order_id, :fee_amount, :fee_percent,
                        :job_cost, :total_cost, :currency, :waived,
                        :waiver_reason, :payment_id, :payment_rail,
                        :payment_status, :user_email, :item_count, :created_at)
                """,
                {
                    "id": charge["id"],
                    "job_id": charge["job_id"],
                    "order_id": charge.get("order_id"),
                    "fee_amount": charge["fee_amount"],
                    "fee_percent": charge["fee_percent"],
                    "job_cost": charge["job_cost"],
                    "total_cost": charge["total_cost"],
                    "currency": charge.get("currency", "USD"),
                    "waived": 1 if charge.get("waived") else 0,
                    "waiver_reason": charge.get("waiver_reason"),
                    "payment_id": charge.get("payment_id"),
                    "payment_rail": charge.get("payment_rail"),
                    "payment_status": charge.get("payment_status", "pending"),
                    "user_email": charge.get("user_email"),
                    "item_count": max(1, int(charge.get("item_count", 1) or 1)),
                    "created_at": charge.get("created_at", time.time()),
                },
            )
            self._conn.commit()

    def get_billing_charge(self, charge_id: str) -> dict[str, Any] | None:
        """Fetch a billing charge by ID."""
        row = self._conn.execute("SELECT * FROM billing_charges WHERE id = ?", (charge_id,)).fetchone()
        if row is None:
            return None
        d = dict(row)
        d["waived"] = bool(d["waived"])
        return d

    def list_billing_charges(
        self,
        limit: int = 50,
        month: int | None = None,
        year: int | None = None,
    ) -> list[dict[str, Any]]:
        """Return billing charges, newest first.

        Optionally filter by calendar month.
        """
        if month is not None and year is not None:
            from datetime import datetime, timezone

            start = datetime(year, month, 1, tzinfo=timezone.utc).timestamp()
            if month == 12:
                end = datetime(year + 1, 1, 1, tzinfo=timezone.utc).timestamp()
            else:
                end = datetime(year, month + 1, 1, tzinfo=timezone.utc).timestamp()
            rows = self._conn.execute(
                "SELECT * FROM billing_charges "
                "WHERE created_at >= ? AND created_at < ? "
                "ORDER BY created_at DESC LIMIT ?",
                (start, end, limit),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM billing_charges ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        results = []
        for row in rows:
            d = dict(row)
            d["waived"] = bool(d["waived"])
            results.append(d)
        return results

    def monthly_billing_summary(
        self,
        year: int | None = None,
        month: int | None = None,
    ) -> dict[str, Any]:
        """Aggregate billing data for a calendar month.

        Returns dict with ``total_fees``, ``job_count``, ``waived_count``.
        """
        from datetime import datetime, timezone

        now = datetime.now(timezone.utc)
        target_year = year if year is not None else now.year
        target_month = month if month is not None else now.month
        start = datetime(target_year, target_month, 1, tzinfo=timezone.utc).timestamp()
        if target_month == 12:
            end = datetime(target_year + 1, 1, 1, tzinfo=timezone.utc).timestamp()
        else:
            end = datetime(target_year, target_month + 1, 1, tzinfo=timezone.utc).timestamp()

        row = self._conn.execute(
            """
            SELECT
                COALESCE(SUM(fee_amount), 0.0) AS total_fees,
                COUNT(*) AS job_count,
                SUM(CASE WHEN waived = 1 THEN 1 ELSE 0 END) AS waived_count
            FROM billing_charges
            WHERE created_at >= ? AND created_at < ?
            """,
            (start, end),
        ).fetchone()
        return {
            "total_fees": round(row["total_fees"], 2),
            "job_count": row["job_count"],
            "waived_count": row["waived_count"],
        }

    def billing_charges_this_month(self) -> int:
        """Count billing charges in the current calendar month."""
        from datetime import datetime, timezone

        now = datetime.now(timezone.utc)
        start = datetime(now.year, now.month, 1, tzinfo=timezone.utc).timestamp()
        row = self._conn.execute(
            "SELECT COUNT(*) AS cnt FROM billing_charges WHERE created_at >= ?",
            (start,),
        ).fetchone()
        return row["cnt"] if row else 0

    def billing_charges_this_month_for_user(self, user_email: str) -> int:
        """Count billing charges for a specific user in the current month."""
        from datetime import datetime, timezone

        now = datetime.now(timezone.utc)
        start = datetime(now.year, now.month, 1, tzinfo=timezone.utc).timestamp()
        row = self._conn.execute(
            "SELECT COUNT(*) AS cnt FROM billing_charges WHERE created_at >= ? AND user_email = ?",
            (start, user_email),
        ).fetchone()
        return row["cnt"] if row else 0

    def billing_charge_items_this_month(self) -> int:
        """Count fulfillment items recorded in billing charges this month."""
        from datetime import datetime, timezone

        now = datetime.now(timezone.utc)
        start = datetime(now.year, now.month, 1, tzinfo=timezone.utc).timestamp()
        row = self._conn.execute(
            """
            SELECT COALESCE(SUM(CASE WHEN item_count < 1 THEN 1 ELSE item_count END), 0) AS cnt
            FROM billing_charges
            WHERE created_at >= ?
            """,
            (start,),
        ).fetchone()
        return int(row["cnt"]) if row else 0

    def billing_charge_items_this_month_for_user(self, user_email: str) -> int:
        """Count fulfillment items for a specific user in the current month."""
        from datetime import datetime, timezone

        now = datetime.now(timezone.utc)
        start = datetime(now.year, now.month, 1, tzinfo=timezone.utc).timestamp()
        row = self._conn.execute(
            """
            SELECT COALESCE(SUM(CASE WHEN item_count < 1 THEN 1 ELSE item_count END), 0) AS cnt
            FROM billing_charges
            WHERE created_at >= ? AND user_email = ?
            """,
            (start, user_email),
        ).fetchone()
        return int(row["cnt"]) if row else 0

    def monthly_fee_total(self) -> float:
        """Sum of fee_amount for billing charges in the current month."""
        from datetime import datetime, timezone

        now = datetime.now(timezone.utc)
        start = datetime(now.year, now.month, 1, tzinfo=timezone.utc).timestamp()
        row = self._conn.execute(
            "SELECT COALESCE(SUM(fee_amount), 0.0) AS total FROM billing_charges WHERE created_at >= ?",
            (start,),
        ).fetchone()
        return round(row["total"], 2) if row else 0.0

    def update_billing_charge(
        self,
        charge_id: str,
        *,
        payment_status: str | None = None,
        refund_reason: str | None = None,
        refunded_at: float | None = None,
    ) -> None:
        """Update fields on an existing billing charge.

        Args:
            charge_id: The charge ID to update.
            payment_status: New payment status value.
            refund_reason: Refund reason (if applicable).
            refunded_at: Timestamp when refunded (if applicable).
        """
        # Build dynamic update query based on provided fields.
        updates = []
        params: dict[str, Any] = {"id": charge_id}

        if payment_status is not None:
            updates.append("payment_status = :payment_status")
            params["payment_status"] = payment_status

        if refund_reason is not None:
            # Need to add these columns to the schema if they don't exist.
            # For now, store in waiver_reason as a fallback.
            updates.append("waiver_reason = :refund_reason")
            params["refund_reason"] = refund_reason

        if refunded_at is not None:
            # Store in created_at field for now (schema limitation).
            # In production, add a refunded_at column.
            pass

        if not updates:
            return

        with self._write_lock:
            query = f"UPDATE billing_charges SET {', '.join(updates)} WHERE id = :id"
            self._conn.execute(query, params)
            self._conn.commit()

    def list_billing_charges_by_status(
        self,
        payment_status: str,
        *,
        limit: int = 1000,
    ) -> list[dict[str, Any]]:
        """Return billing charges filtered by payment status.

        Args:
            payment_status: Filter by this payment status.
            limit: Maximum records to return.

        Returns:
            List of charge dicts.
        """
        rows = self._conn.execute(
            "SELECT * FROM billing_charges WHERE payment_status = ? ORDER BY created_at ASC LIMIT ?",
            (payment_status, limit),
        ).fetchall()
        results = []
        for row in rows:
            d = dict(row)
            d["waived"] = bool(d["waived"])
            results.append(d)
        return results

    def get_job_status(self, job_id: str) -> str | None:
        """Get the status of a job by ID.

        Args:
            job_id: The job identifier.

        Returns:
            The job status string, or ``None`` if not found.
        """
        row = self._conn.execute("SELECT status FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return row["status"] if row else None

    # ------------------------------------------------------------------
    # Payment methods
    # ------------------------------------------------------------------

    def save_payment_method(self, method: dict[str, Any]) -> None:
        """Insert or replace a saved payment method."""
        with self._write_lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO payment_methods
                    (id, user_id, rail, provider_ref, method_ref,
                     label, is_default, created_at)
                VALUES (:id, :user_id, :rail, :provider_ref, :method_ref,
                        :label, :is_default, :created_at)
                """,
                {
                    "id": method["id"],
                    "user_id": method["user_id"],
                    "rail": method["rail"],
                    "provider_ref": method["provider_ref"],
                    "method_ref": method.get("method_ref"),
                    "label": method.get("label"),
                    "is_default": 1 if method.get("is_default") else 0,
                    "created_at": method.get("created_at", time.time()),
                },
            )
            self._conn.commit()

    def get_default_payment_method(
        self,
        user_id: str,
    ) -> dict[str, Any] | None:
        """Return the default payment method for a user, or ``None``."""
        row = self._conn.execute(
            "SELECT * FROM payment_methods WHERE user_id = ? AND is_default = 1 LIMIT 1",
            (user_id,),
        ).fetchone()
        if row is None:
            return None
        d = dict(row)
        d["is_default"] = bool(d["is_default"])
        return d

    def list_payment_methods(
        self,
        user_id: str,
    ) -> list[dict[str, Any]]:
        """Return all payment methods for a user."""
        rows = self._conn.execute(
            "SELECT * FROM payment_methods WHERE user_id = ? ORDER BY created_at",
            (user_id,),
        ).fetchall()
        results = []
        for row in rows:
            d = dict(row)
            d["is_default"] = bool(d["is_default"])
            results.append(d)
        return results

    # ------------------------------------------------------------------
    # Payments
    # ------------------------------------------------------------------

    def save_payment(self, payment: dict[str, Any]) -> None:
        """Insert a payment transaction record."""
        now = time.time()
        with self._write_lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO payments
                    (id, charge_id, provider_id, rail, amount, currency,
                     status, tx_hash, error, created_at, updated_at)
                VALUES (:id, :charge_id, :provider_id, :rail, :amount,
                        :currency, :status, :tx_hash, :error,
                        :created_at, :updated_at)
                """,
                {
                    "id": payment["id"],
                    "charge_id": payment["charge_id"],
                    "provider_id": payment["provider_id"],
                    "rail": payment["rail"],
                    "amount": payment["amount"],
                    "currency": payment.get("currency", "USD"),
                    "status": payment.get("status", "pending"),
                    "tx_hash": payment.get("tx_hash"),
                    "error": payment.get("error"),
                    "created_at": payment.get("created_at", now),
                    "updated_at": payment.get("updated_at", now),
                },
            )
            self._conn.commit()

    def update_payment_status(
        self,
        payment_id: str,
        status: str,
        tx_hash: str | None = None,
    ) -> None:
        """Update the status (and optionally tx_hash) of a payment."""
        with self._write_lock:
            if tx_hash is not None:
                self._conn.execute(
                    "UPDATE payments SET status = ?, tx_hash = ?, updated_at = ? WHERE id = ?",
                    (status, tx_hash, time.time(), payment_id),
                )
            else:
                self._conn.execute(
                    "UPDATE payments SET status = ?, updated_at = ? WHERE id = ?",
                    (status, time.time(), payment_id),
                )
            self._conn.commit()

    # ------------------------------------------------------------------
    # Data retention & GDPR deletion
    # ------------------------------------------------------------------

    def purge_old_billing_charges(self, *, retain_days: int = 2555) -> int:
        """Delete billing charges older than retain_days.

        Default retention is ~7 years (2555 days) for tax compliance.

        :param retain_days: Number of days to retain.
        :returns: Number of records deleted.
        """
        cutoff = time.time() - (retain_days * 86400)
        with self._write_lock:
            cursor = self._conn.execute(
                "DELETE FROM billing_charges WHERE created_at < ?",
                (cutoff,),
            )
            self._conn.commit()
            count = cursor.rowcount
        if count > 0:
            logger.info("Purged %d billing charges older than %d days", count, retain_days)
        return count

    def purge_old_payments(self, *, retain_days: int = 2555) -> int:
        """Delete payment records older than retain_days.

        :param retain_days: Number of days to retain.
        :returns: Number of records deleted.
        """
        cutoff = time.time() - (retain_days * 86400)
        with self._write_lock:
            cursor = self._conn.execute(
                "DELETE FROM payments WHERE created_at < ?",
                (cutoff,),
            )
            self._conn.commit()
            count = cursor.rowcount
        if count > 0:
            logger.info("Purged %d payment records older than %d days", count, retain_days)
        return count

    def delete_user_billing_data(self, user_id: str) -> dict[str, int]:
        """Delete all billing data for a user (GDPR right-to-erasure).

        Removes payment methods associated with the user.

        :param user_id: The user identifier.
        :returns: Dict with counts of deleted records by table.
        """
        deleted: dict[str, int] = {}
        with self._write_lock:
            cursor = self._conn.execute(
                "DELETE FROM payment_methods WHERE user_id = ?",
                (user_id,),
            )
            deleted["payment_methods"] = cursor.rowcount

            self._conn.commit()

        logger.info(
            "Deleted billing data for user %s: %s",
            user_id,
            deleted,
        )
        return deleted

    # ------------------------------------------------------------------
    # Print history
    # ------------------------------------------------------------------

    def save_print_record(self, record: dict[str, Any]) -> int:
        """Insert a print history record and return the row id."""
        with self._write_lock:
            cur = self._conn.execute(
                """
                INSERT INTO print_history
                    (job_id, printer_name, file_name, status,
                     duration_seconds, material_type, file_hash,
                     slicer_profile, notes, agent_id, metadata,
                     started_at, completed_at, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record["job_id"],
                    record["printer_name"],
                    record.get("file_name"),
                    record["status"],
                    record.get("duration_seconds"),
                    record.get("material_type"),
                    record.get("file_hash"),
                    record.get("slicer_profile"),
                    record.get("notes"),
                    record.get("agent_id"),
                    json.dumps(record["metadata"]) if record.get("metadata") else None,
                    record.get("started_at"),
                    record.get("completed_at"),
                    record.get("created_at", time.time()),
                ),
            )
            self._conn.commit()
            return cur.lastrowid  # type: ignore[return-value]

    def get_print_record(self, job_id: str) -> dict[str, Any] | None:
        """Fetch a print history record by job_id, or ``None`` if not found."""
        row = self._conn.execute(
            "SELECT * FROM print_history WHERE job_id = ? ORDER BY id DESC LIMIT 1",
            (job_id,),
        ).fetchone()
        if row is None:
            return None
        d = dict(row)
        if d.get("metadata"):
            d["metadata"] = json.loads(d["metadata"])
        return d

    #: How long an ended print took, in seconds, as SQL over a
    #: ``print_outcomes`` row named ``o``
    #: (:func:`kiln.print_figures.row_took` in Python).
    _PRINT_TOOK = (
        "CASE WHEN o.print_seconds > 0 THEN o.print_seconds "
        "WHEN (o.determined_by = 'observed' OR o.outcome = 'unknown') AND o.ended_at >= o.created_at "
        "THEN o.ended_at - o.created_at END"
    )

    @classmethod
    def _every_print_sql(cls) -> str:
        """One row for every print this computer saw end, in the print
        history's columns, as a relation to select from.

        A job the queue ran is its ``print_history`` row; any other print is
        its own ``print_outcomes`` row, which every print Kiln starts has.
        The print a queue job started has both and is taken once, as the job:
        by the job's id, or as the print that opened on that printer while the
        job ran.  Left out: a print still running, and a job known only from
        the printer's own log (:meth:`printer_log_summary`).  ``judged`` is 1
        for an ending that says something about the printer.
        """
        judged = judged_ending_sql("o", about=ABOUT_THE_MACHINE)
        return f"""(
            SELECT id, job_id, printer_name, file_name, status, duration_seconds, material_type,
                   file_hash, slicer_profile, notes, agent_id, metadata, started_at, completed_at,
                   created_at, NULL AS material_grams,
                   CASE WHEN status IN ('completed', 'failed') THEN 1 ELSE 0 END AS judged
            FROM print_history
            UNION ALL
            SELECT NULL AS id, o.job_id, o.printer_name, o.file_name,
                   CASE o.outcome WHEN 'success' THEN 'completed' WHEN 'partial' THEN 'failed'
                        ELSE o.outcome END AS status,
                   {cls._PRINT_TOOK} AS duration_seconds, o.material_type, o.file_hash,
                   NULL AS slicer_profile, CASE WHEN o.note_by IS NOT NULL THEN o.notes END AS notes,
                   o.agent_id, NULL AS metadata, o.created_at AS started_at, o.ended_at AS completed_at,
                   o.created_at, o.material_grams, CASE WHEN {judged} THEN 1 ELSE 0 END AS judged
            FROM print_outcomes AS o
            WHERE o.outcome <> 'pending' AND COALESCE(o.determined_by, '') <> '{PRINTER_LOG}'
              AND o.job_id NOT IN (SELECT job_id FROM print_history)
              AND NOT EXISTS (
                  SELECT 1 FROM print_history AS h
                  WHERE h.printer_name = o.printer_name AND h.started_at IS NOT NULL
                    AND o.created_at >= h.started_at - {cls.PRINT_MATCH_BEFORE_S}
                    AND o.created_at <= COALESCE(h.completed_at, h.started_at + {cls.PRINT_MATCH_OPEN_S})
              )
        ) AS every_print"""

    @staticmethod
    def _print_history_where(printer_name: str | None, status: str | None) -> tuple[str, list[Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if printer_name is not None:
            clauses.append("printer_name = ?")
            params.append(printer_name)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        return (" WHERE " + " AND ".join(clauses)) if clauses else "", params

    def list_print_history(
        self,
        printer_name: str | None = None,
        status: str | None = None,
        limit: int = 50,
        *,
        queue_only: bool = False,
    ) -> list[dict[str, Any]]:
        """Return print history records, newest first: every print this
        computer saw end, whichever way it was started.

        Args:
            printer_name: Filter by printer name, or ``None`` for all.
            status: Filter by status string, or ``None`` for all.
            limit: Maximum rows to return.
            queue_only: Only the jobs the queue ran, for a reader that sets
                them beside the outcome rows itself.
        """
        where, params = self._print_history_where(printer_name, status)
        relation = "print_history" if queue_only else self._every_print_sql()
        params.append(limit)
        rows = self._conn.execute(
            f"SELECT * FROM {relation}{where} ORDER BY COALESCE(completed_at, started_at, created_at) DESC LIMIT ?",
            params,
        ).fetchall()

        results: list[dict[str, Any]] = []
        for row in rows:
            d = dict(row)
            if d.get("metadata"):
                d["metadata"] = json.loads(d["metadata"])
            if d.get("id", 0) is None:
                del d["id"]
            d.pop("judged", None)
            if d.get("material_grams", 0) is None:
                del d["material_grams"]
            results.append(d)
        return results

    def count_print_history(
        self,
        printer_name: str | None = None,
        status: str | None = None,
    ) -> int:
        """Count print history rows matching the same filters as the listing.

        Lets a limited listing say "20 of 400" instead of presenting its
        page as the whole story.
        """
        where, params = self._print_history_where(printer_name, status)
        row = self._conn.execute(f"SELECT COUNT(*) FROM {self._every_print_sql()}{where}", params).fetchone()
        return int(row[0]) if row else 0

    def print_durations(self, file_hash: str) -> list[float]:
        """How long each print of the file *file_hash* took, in seconds, for
        the prints whose time is known."""
        rows = self._conn.execute(
            f"SELECT duration_seconds FROM {self._every_print_sql()} "
            "WHERE file_hash = ? AND duration_seconds IS NOT NULL",
            (file_hash,),
        ).fetchall()
        return [float(r[0]) for r in rows]

    def get_printer_stats(self, printer_name: str) -> dict[str, Any]:
        """Aggregate statistics for a printer, over every print it was seen
        to end (:meth:`list_print_history`).

        Returns dict with ``total_prints``, ``success_rate``,
        ``settled_prints``, ``avg_duration_seconds``, and ``total_print_hours``.
        ``success_rate`` is over the settled prints, and ``settled_prints``
        is how many those are.
        """
        row = self._conn.execute(
            f"""
            SELECT
                COUNT(*) AS total_prints,
                SUM(judged) AS settled,
                SUM(CASE WHEN status = 'completed' THEN judged ELSE 0 END) AS successes,
                AVG(duration_seconds) AS avg_duration,
                COALESCE(SUM(duration_seconds), 0.0) AS total_seconds
            FROM {self._every_print_sql()}
            WHERE printer_name = ?
            """,
            (printer_name,),
        ).fetchone()
        total = row["total_prints"] if row else 0
        settled = (row["settled"] or 0) if row else 0
        successes = (row["successes"] or 0) if row else 0
        avg_dur = row["avg_duration"] if row else None
        total_secs = row["total_seconds"] if row else 0.0
        return {
            "printer_name": printer_name,
            "total_prints": total,
            "settled_prints": settled,
            "success_rate": round(successes / settled, 4) if settled > 0 else 0.0,
            "avg_duration_seconds": round(avg_dur, 1) if avg_dur is not None else None,
            "total_print_hours": round(total_secs / 3600.0, 2),
        }

    def update_print_notes(self, job_id: str, notes: str) -> bool:
        """Write *notes* on the print *job_id* names: the queue job's record,
        else the print's own outcome row, where it is an agent's note and
        never replaces the person's (:mod:`kiln.outcome_note`).

        Returns ``True`` if a row was updated.
        """
        from kiln.outcome_note import clean_note

        with self._write_lock:
            cur = self._conn.execute(
                "UPDATE print_history SET notes = ? WHERE job_id = ?",
                (notes, job_id),
            )
            written = cur.rowcount > 0
            note = clean_note(notes)
            if not written and note:
                row = self._conn.execute(
                    "SELECT id, note_by FROM print_outcomes WHERE job_id = ? AND outcome <> 'pending' "
                    "ORDER BY created_at DESC LIMIT 1",
                    (job_id,),
                ).fetchone()
                if row is not None and row[1] != "person":
                    self._write_note_locked(row[0], {"notes": note, "note_by": "agent"}, row[1], ending_taken=True)
                    written = True
            self._conn.commit()
            return written

    # ------------------------------------------------------------------
    # Agent memory
    # ------------------------------------------------------------------

    def save_memory(
        self,
        agent_id: str,
        scope: str,
        key: str,
        value: Any,
        *,
        ttl_seconds: int | None = None,
    ) -> None:
        """Insert or replace an agent memory entry.

        The *value* is JSON-encoded before storage.  When *ttl_seconds* is
        provided the entry will expire after that many seconds.  Overwriting
        an existing key auto-increments the version number.

        Args:
            agent_id: Agent identifier.
            scope: Namespace scope (e.g. ``"global"``, ``"printer:ender3"``).
            key: Memory key name.
            value: Value to store (will be JSON-encoded).
            ttl_seconds: Optional time-to-live in seconds.  ``None`` means
                the entry never expires.
        """
        now = time.time()
        expires_at = (now + ttl_seconds) if ttl_seconds is not None else None
        with self._write_lock:
            # Read current version for auto-increment
            row = self._conn.execute(
                "SELECT version, created_at FROM agent_memory WHERE agent_id = ? AND scope = ? AND key = ?",
                (agent_id, scope, key),
            ).fetchone()
            if row is not None:
                new_version = row["version"] + 1
                original_created = row["created_at"]
            else:
                new_version = 1
                original_created = now

            self._conn.execute(
                """
                INSERT OR REPLACE INTO agent_memory
                    (agent_id, scope, key, value, created_at, updated_at,
                     version, expires_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (agent_id, scope, key, json.dumps(value), original_created, now, new_version, expires_at),
            )
            self._conn.commit()

    def get_memory(
        self,
        agent_id: str,
        scope: str,
        key: str,
    ) -> Any | None:
        """Fetch a single agent memory value, or ``None`` if not found or expired."""
        row = self._conn.execute(
            "SELECT value FROM agent_memory "
            "WHERE agent_id = ? AND scope = ? AND key = ? "
            "AND (expires_at IS NULL OR expires_at > ?)",
            (agent_id, scope, key, time.time()),
        ).fetchone()
        if row is None:
            return None
        return json.loads(row["value"])

    def list_memory(
        self,
        agent_id: str,
        scope: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return all non-expired memory entries for an agent.

        Args:
            agent_id: The agent whose memory to retrieve.
            scope: Optional scope filter.
        """
        now = time.time()
        if scope is not None:
            rows = self._conn.execute(
                "SELECT * FROM agent_memory "
                "WHERE agent_id = ? AND scope = ? "
                "AND (expires_at IS NULL OR expires_at > ?) "
                "ORDER BY updated_at DESC",
                (agent_id, scope, now),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM agent_memory "
                "WHERE agent_id = ? "
                "AND (expires_at IS NULL OR expires_at > ?) "
                "ORDER BY updated_at DESC",
                (agent_id, now),
            ).fetchall()
        results: list[dict[str, Any]] = []
        for row in rows:
            d = dict(row)
            d["value"] = json.loads(d["value"])
            results.append(d)
        return results

    def delete_memory(
        self,
        agent_id: str,
        scope: str,
        key: str,
    ) -> bool:
        """Delete a single agent memory entry.

        Returns ``True`` if a row was deleted.
        """
        with self._write_lock:
            cur = self._conn.execute(
                "DELETE FROM agent_memory WHERE agent_id = ? AND scope = ? AND key = ?",
                (agent_id, scope, key),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def clean_expired_notes(self) -> int:
        """Delete all expired agent memory entries.

        Returns the number of rows deleted.
        """
        with self._write_lock:
            cur = self._conn.execute(
                "DELETE FROM agent_memory WHERE expires_at IS NOT NULL AND expires_at < ?",
                (time.time(),),
            )
            self._conn.commit()
            return cur.rowcount

    # ------------------------------------------------------------------
    # Print outcomes (cross-printer learning)
    # ------------------------------------------------------------------

    # The full outcome vocabulary.  ``success`` / ``failed`` / ``partial``
    # are DECIDED, learning-bearing outcomes: a print ran to a judged end
    # and its settings earned a verdict.  The other three are not:
    # ``pending``  — the print started and, as far as Kiln knows, has not
    #                ended (opened at print start so no print is ever lost);
    # ``unknown``  — the print ended while nothing was watching and the
    #                machine could not honestly say how (a known unknown —
    #                never guessed into a success);
    # ``cancelled``— the user aborted; says nothing about the settings.
    # Rate math and proven-settings read ONLY judged endings
    # (:func:`kiln.failure_vocabulary.is_judged_ending`): about the print, a
    # success or a bad print; about the printer, a machine stop too.  A
    # power cut or a run-out spool is kept and judged nowhere.
    VALID_OUTCOMES = frozenset(
        {"success", "failed", "partial", "cancelled", "pending", "unknown"}
    )
    LEARNING_OUTCOMES = frozenset({"success", "failed", "partial"})
    UNRESOLVED_OUTCOMES = frozenset({"pending", "unknown"})
    # Who settled the ending, weakest to strongest: ``inferred`` (read off
    # printer state on a later reconnect), ``seen`` (a camera frame judged
    # at the ending), ``observed`` (a live process watched the terminal
    # edge), ``user_reported`` (the person holding the part said so).  A
    # later record never downgrades a stronger one -- see
    # ``_resolve_row_locked``.  Below them all sits ``printer_log``
    # (:data:`kiln.failure_vocabulary.PRINTER_LOG`): a job copied from the
    # printer's own log, which Kiln neither started nor watched.  It says the
    # job ran to its end or stopped, never how the part came out, so it is a
    # success for no reader until the person says how it went.
    #: The words a person, an agent or a watcher may settle something with.
    VALID_DETERMINED_BY = frozenset({"observed", "inferred", "seen", "user_reported"})
    #: Those, and the one only a copy of a printer's own log carries.  A
    #: door that takes a caller's word reads :attr:`VALID_DETERMINED_BY`, so
    #: nobody can relabel a print they saw as one nobody saw.
    PRINT_OUTCOME_DETERMINED_BY = VALID_DETERMINED_BY | {PRINTER_LOG}
    DETERMINED_BY_RANK = {PRINTER_LOG: 0, "inferred": 1, "seen": 2, "observed": 3, "user_reported": 4}
    #: How a job copied from a printer's own log is named (``job_id``).
    PRINTER_LOG_JOB_PREFIXES = ("moonraker:",)
    #: The identity a print row carries beyond its label.  One roster: the
    #: fresh schema, the migration, the insert and the resolve all read it.
    PRINT_OUTCOME_IDENTITY_COLUMNS = {
        "version_id": "TEXT",
        "design_id": "TEXT",
        "branch_id": "TEXT",
        "machine_fingerprint": "TEXT",
        "printer_model": "TEXT",
        "nozzle_diameter_mm": "REAL",
        "ended_at": "REAL",
        "account_sync_id": "TEXT",
    }

    #: The print-time pair on an outcome row; see ``_migrate_print_outcomes``.
    PRINT_TIME_COLUMNS = ("estimated_seconds", "print_seconds")

    #: Which slicer made the printed file, read from it at the start.
    SLICER_COLUMNS = ("slicer_name", "slicer_version")

    #: Why the print did not run as its file was sliced; see
    #: :mod:`kiln.ran_as_sliced`.
    RAN_AS_SLICED_COLUMNS = ("not_as_sliced",)

    #: Evidence about a print, written beside its ending and never read into
    #: a verdict here: a one-way code of the settings the sent file was
    #: sliced with, how far the print had got when it ended (a 0..1 share
    #: and a layer number), the recorded spool that fed it, and the firmware
    #: version the printer reported.  See :mod:`kiln.print_evidence`.
    PRINT_EVIDENCE_COLUMNS = {
        "settings_code": "TEXT",
        "progress_at_end": "REAL",
        "layer_at_end": "INTEGER",
        "spool_id": "TEXT",
        "firmware_version": "TEXT",
        "experiment": "TEXT",
    }
    #: The evidence a start writes, by the job id the start opened.
    #: ``experiment`` is the word for a sent file that is an experiment
    #: (:func:`kiln.experimental_print.recorded_word`); empty for any other.
    START_EVIDENCE_COLUMNS = ("settings_code", "spool_id", "firmware_version", "experiment")
    #: ``start_event_id``: the id of the record Kiln's servers made for this
    #: print's start (:func:`kiln.print_consent.as_start_event_id`), written
    #: once at the start and held by one row only; the ending sent to the
    #: account names it.  ``reached_plastic``: 1 when plastic was laid before
    #: the print ended, 0 when it ended before any was, NULL when not known.
    #: ``account_at_start``: whose the print is, written as the row is made
    #: and never changed; ``account_sent_to``: the accounts the row was sent
    #: to, apart by spaces.  Both are :mod:`kiln.print_accounts`' and are kept
    #: on this computer.  ``asked_from``: which AI app asked for the print, or
    #: how it came to start, written as the row is made and never changed
    #: (:mod:`kiln.print_asked_from`).
    START_KEY_COLUMNS = {
        "start_event_id": "TEXT",
        "reached_plastic": "INTEGER",
        "account_at_start": "TEXT",
        "account_sent_to": "TEXT",
        "asked_from": "TEXT",
    }
    #: How much plastic a print used (:mod:`kiln.material_used`): the grams,
    #: where the figure came from, the filament it is for, and a JSON list
    #: of grams per extruder when the file states more than one.
    MATERIAL_USE_COLUMNS = {
        "material_grams": "REAL",
        "material_basis": "TEXT",
        "material_label": "TEXT",
        "material_grams_by_extruder": "TEXT",
    }
    #: What was said of the spools a print used, and what came back for it
    #: (:mod:`kiln.print_filaments`), each as JSON.  The first is for the
    #: person's account alone: no other read of a print's row has it.
    SPOOL_COLUMNS = ("spools_said", "printed_with")
    #: How long after an ending a row with no open start still takes that
    #: ending's progress reading (seconds).
    PROGRESS_JUST_ENDED_S = 60.0
    #: Which slice record the printed file resolved to at the start, and
    #: what kind of part that is (``kiln.print_lineage``).  Kept on this
    #: computer; not among the fields that go to the account.
    PART_COLUMNS = ("lineage_id", "part_source")

    def save_print_outcome(self, outcome: dict[str, Any]) -> int:
        """Save a print outcome record.  Returns row id.

        A row that settled (anything but ``pending``) is then offered to the
        person's Kiln account (:func:`kiln.outcome_courier.push_soon`), and a
        print that was shared is shared again with what the row says now
        (:meth:`_share_again`): every door that writes an ending comes through
        here, so none has to remember to.  That never raises and never waits
        on the network.
        """
        from kiln import print_keeping

        level = print_keeping.level_of(
            outcome.get("printer_name"), outcome.get("file_name") or outcome.get("job_id"),
        )
        if level == print_keeping.NONE:
            raise ValueError(f"Print {outcome.get('job_id')!r} is not kept; no record is written")
        if level == print_keeping.LOCAL and not outcome.get("kept"):
            outcome = {**outcome, "kept": print_keeping.LOCAL}
        row_id = self._save_print_outcome(outcome)
        if outcome.get("outcome") != "pending":
            self._offer_settled(outcome.get("printer_name"), row_id)
        return row_id

    def _offer_settled(self, printer_name: Any, row_id: int) -> None:
        """Offer the row *row_id* of *printer_name*'s, which just settled, to
        the person's Kiln account and to those it was shared with, and the
        printer its check-in.  Never raises and never waits on the network."""
        try:
            from kiln.outcome_courier import push_soon

            push_soon()
        except Exception:  # noqa: BLE001 -- the account copy never blocks a record
            pass
        self._share_again("id = ?", row_id)
        self._printer_checkin_soon(printer_name)

    def _share_again(self, where: str, value: Any) -> None:
        """Share how each print *where* finds went again, when it was shared
        and its record now says something else
        (:func:`kiln.community_outbox.word_changed`).  Never raises and never
        waits on the network."""
        try:
            rows = [
                self._outcome_row_to_dict(row)
                for row in self._conn.execute(f"SELECT * FROM print_outcomes WHERE {where}", (value,)).fetchall()
            ]
        except Exception:  # noqa: BLE001 -- a shared copy never blocks a record
            logger.debug("a print's changed ending was not shared", exc_info=True)
            return
        if not rows:
            return
        sharing = threading.Thread(target=self._share_rows, args=(rows,), name="kiln-share-again", daemon=True)
        sharing.start()
        # Done in a moment as a rule; a record never waits long for its shared copy.
        sharing.join(_SHARE_AGAIN_WAIT_S)

    def _share_rows(self, rows: list[dict[str, Any]]) -> None:
        """Share each of *rows* again, trying once more after each wait in
        :data:`_SHARE_AGAIN_RETRY_S` while the shared copy cannot be written;
        a later try shares what the record says by then.  Never raises."""
        from kiln.community_outbox import word_changed

        for wait in (0.0, *_SHARE_AGAIN_RETRY_S):
            if wait:
                time.sleep(wait)
            left = []
            for row in rows:
                try:
                    now = self.print_outcome_row(row["id"]) if wait else row
                    if now:
                        word_changed(now, self)
                except Exception:  # noqa: BLE001 -- tried again below
                    logger.debug("a print's changed ending was not shared yet", exc_info=True)
                    left.append(row)
            rows = left
            if not rows:
                return
        logger.warning("%d print ending(s) changed here and the shared copy could not be updated", len(rows))

    def _repair_record_changed(self, machine_fingerprint: str) -> None:
        """When a machine's repair record changes, the prints of it that were
        shared are shared again with what their records say now."""
        self._share_again("outcome IN ('failed', 'partial') AND machine_fingerprint = ?", machine_fingerprint)

    def name_failure(self, row_id: int, failure_mode: str, *, print_error: Any) -> bool:
        """Write the mode *print_error* names onto the failure Kiln recorded
        under that code with no mode named.

        Only while the row still says what Kiln recorded by itself: an
        answer, a note or a correction that came first stands.  A row that
        takes it is offered to the account again.  Returns whether it did.
        """
        from kiln.failure_vocabulary import UNNAMED_CAUSE, VALID_FAILURE_MODES

        code = normalize_print_error(print_error)
        if failure_mode not in VALID_FAILURE_MODES or code is None:
            return False
        with self._write_lock:
            took = self._conn.execute(
                "UPDATE print_outcomes SET failure_mode = ?, account_pushed_state = NULL "
                "WHERE id = ? AND outcome = 'failed' AND failure_mode = ? AND print_error = ? "
                "AND agent_id = 'auto' AND determined_by IN ('observed', 'inferred') AND note_by IS NULL",
                (failure_mode, row_id, UNNAMED_CAUSE, code),
            ).rowcount
            self._conn.commit()
            row = self._conn.execute(
                "SELECT printer_name FROM print_outcomes WHERE id = ?", (row_id,)
            ).fetchone()
        if not took:
            return False
        self._offer_settled(row[0] if row else None, row_id)
        return True

    def _printer_checkin_soon(self, printer_name: Any) -> None:
        """Offer the printer *printer_name* its check-in
        (:func:`kiln._pro_printer_checkin_bridge.ask_soon`).  Never raises and
        never waits on the network."""
        try:
            from kiln._pro_printer_checkin_bridge import ask_soon

            ask_soon(printer_name, db=self)
        except Exception:  # noqa: BLE001 -- a check-in never blocks a record
            pass

    def _save_print_outcome(self, outcome: dict[str, Any]) -> int:
        """Save a print outcome record.  Returns row id.

        Upsert semantics on ``job_id`` (unique index): if a row for the
        same job already exists and is unresolved (``pending`` /
        ``unknown``), the new record RESOLVES it in place.  If the
        existing row is already decided, a non-auto (agent- or
        user-curated) record updates it — the documented "agents can
        refine an auto-recorded outcome" contract — while an
        ``agent_id='auto'`` record never overwrites a decided row.
        """
        outcome_val = outcome.get("outcome", "")
        if outcome_val not in self.VALID_OUTCOMES:
            raise ValueError(f"Invalid outcome {outcome_val!r}. Must be one of: {_listed(sorted(self.VALID_OUTCOMES))}")
        determined_by = outcome.get("determined_by")
        if determined_by and determined_by not in self.PRINT_OUTCOME_DETERMINED_BY:
            raise ValueError(
                f"Invalid determined_by {determined_by!r}. Must be one of: {_listed(sorted(self.VALID_DETERMINED_BY))}"
            )
        if outcome.get("quality_grade") and outcome["quality_grade"] not in {"excellent", "good", "acceptable", "poor"}:
            raise ValueError(f"Invalid quality_grade {outcome['quality_grade']!r}")
        # Validate against the one canonical vocabulary
        # (kiln.failure_vocabulary) so this layer accepts exactly the modes
        # the tool layer does.
        from kiln.failure_vocabulary import VALID_FAILURE_MODES
        if outcome.get("failure_mode") and outcome["failure_mode"] not in VALID_FAILURE_MODES:
            raise ValueError(f"Invalid failure_mode {outcome['failure_mode']!r}")
        # The note as the row keeps it: cleaned, capped, and labelled with
        # who wrote it (kiln.outcome_note); a label outside the two words
        # raises, like a bad determined_by.
        from kiln.outcome_note import clean_note, note_by_word

        outcome = dict(outcome)
        outcome["notes"] = clean_note(outcome.get("notes"))
        outcome["note_by"] = note_by_word(outcome.get("note_by")) if outcome["notes"] else None
        # Read before the lock: it looks a locked design up.  Only a row made
        # below takes it, and it is the one place a row is made.
        whose = print_accounts.whose(outcome, started=outcome_val == "pending")
        asked_from = print_asked_from.for_row(outcome.get("asked_from"), started=outcome_val == "pending")
        already_with = print_accounts.already_with(outcome)

        with self._write_lock:
            existing = self._conn.execute(
                "SELECT id, outcome, agent_id FROM print_outcomes WHERE job_id = ? "
                "ORDER BY created_at DESC LIMIT 1",
                (outcome["job_id"],),
            ).fetchone()
            if existing is not None:
                existing_id, existing_outcome, _ = (
                    existing[0], existing[1], existing[2],
                )
                incoming_is_auto = outcome.get("agent_id") == "auto"
                # An earlier print of this file that ended ``unknown`` holds
                # the label.  A watcher's ending for a print opened after it
                # belongs to that later print, not to the earlier one.
                if (
                    existing_outcome == "unknown" and incoming_is_auto
                    and outcome_val != "pending" and outcome.get("printer_name")
                ):
                    later = self._later_print_of_same_file_locked(existing_id, outcome)
                    if later is not None:
                        self._resolve_row_locked(later["id"], outcome)
                        return later["id"]
                if existing_outcome in self.UNRESOLVED_OUTCOMES or not incoming_is_auto:
                    self._resolve_row_locked(existing_id, outcome)
                    return existing_id
                # A decided row already carries this label.  A printer names
                # a job by its file, so a LATER print of the same file ends
                # under the same label: its ending belongs to the print still
                # open on this printer, opened after that row ended.  Without
                # this every reprint stays pending and is lost to the record.
                if outcome_val != "pending" and outcome.get("printer_name"):
                    later = self._later_print_of_same_file_locked(existing_id, outcome)
                    if later is not None:
                        # Keeps its own job id: the label is the earlier print's.
                        self._resolve_row_locked(later["id"], outcome)
                        return later["id"]
                # Auto-record vs an already-decided row: the decided row
                # wins (a human or agent verdict outranks the hook).
                raise ValueError(
                    f"Outcome for job_id {outcome['job_id']!r} already recorded"
                )
            # No row under this job id.  If this is a DECIDED ending and a
            # pending row is open for the same printer, this ending most
            # plausibly belongs to it: the start side keyed the row with a
            # synthetic id because the printer's own job label isn't known
            # until firmware reports it.  Resolve that row — adopting the
            # real job id — instead of inserting a duplicate.
            if outcome_val != "pending" and outcome.get("printer_name"):
                # The printer's job label (job_id here) is usually the
                # file stem, so it participates in name matching too.
                match = self._match_pending_locked(
                    outcome["printer_name"],
                    outcome.get("file_name") or outcome.get("job_id"),
                )
                if match is not None:
                    self._resolve_row_locked(
                        match["id"], outcome, new_job_id=outcome["job_id"],
                    )
                    return match["id"]
            identity = list(self._identity_values(outcome))
            if identity[6] is None and outcome_val not in self.UNRESOLVED_OUTCOMES:
                identity[6] = time.time()  # a decided insert ends now
            try:
                cur = self._conn.execute(
                    """INSERT INTO print_outcomes
                       (job_id, printer_name, file_name, file_hash, material_type,
                        outcome, quality_grade, failure_mode, settings, environment,
                        notes, agent_id, determined_by, print_error, created_at,
                        version_id, design_id, branch_id, machine_fingerprint,
                        printer_model, nozzle_diameter_mm, ended_at, account_sync_id,
                        note_by, kept, account_at_start, account_sent_to, asked_from)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                               ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        outcome["job_id"],
                        outcome["printer_name"],
                        outcome.get("file_name"),
                        outcome.get("file_hash"),
                        outcome.get("material_type"),
                        outcome["outcome"],
                        outcome.get("quality_grade"),
                        outcome.get("failure_mode"),
                        json.dumps(outcome["settings"]) if outcome.get("settings") else None,
                        json.dumps(outcome["environment"]) if outcome.get("environment") else None,
                        outcome.get("notes"),
                        outcome.get("agent_id"),
                        outcome.get("determined_by"),
                        normalize_print_error(outcome.get("print_error")),
                        outcome.get("created_at", time.time()),
                        *identity,
                        outcome.get("note_by"),
                        outcome.get("kept") if outcome.get("kept") == "local" else None,
                        whose,
                        already_with,
                        asked_from,
                    ),
                )
                self._conn.commit()
                return cur.lastrowid  # type: ignore[return-value]
            except (sqlite3.IntegrityError, Exception) as exc:
                # sqlite3.IntegrityError on SQLite; psycopg2.IntegrityError
                # (also a subclass of DB-API IntegrityError) on Postgres.
                if "integrity" in type(exc).__name__.lower() or isinstance(exc, sqlite3.IntegrityError):
                    raise ValueError(f"Outcome for job_id {outcome['job_id']!r} already recorded") from exc
                raise

    def _later_print_of_same_file_locked(
        self, decided_id: int, outcome: dict[str, Any],
    ) -> dict[str, Any] | None:
        """The pending row a reprint's ending belongs to, or ``None``.  Caller
        holds the lock.  Only a row opened after the decided row ended: a
        print still open from before that ending is not the one that just
        finished."""
        row = self._conn.execute(
            "SELECT ended_at, created_at FROM print_outcomes WHERE id = ?", (decided_id,)
        ).fetchone()
        ended = (row[0] or row[1]) if row is not None else None
        match = self._match_pending_locked(
            outcome["printer_name"], outcome.get("file_name") or outcome.get("job_id"),
        )
        if match is None or ended is None or float(match.get("created_at") or 0) <= float(ended):
            return None
        return match

    def _match_pending_locked(
        self,
        printer_name: str,
        file_name: str | None,
    ) -> dict[str, Any] | None:
        """Pending-row matching for an arriving ending.  Caller holds the lock.

        A file-stem match claims its row; with no stem to compare, only a
        LONE pending row for the printer is claimed — with several open,
        guessing which one this ending belongs to could stamp the wrong
        print, so none is claimed and the arrival inserts fresh.
        """
        rows = self._conn.execute(
            "SELECT * FROM print_outcomes WHERE printer_name = ? AND outcome = 'pending' "
            "ORDER BY created_at ASC",
            (printer_name,),
        ).fetchall()
        if not rows:
            return None
        candidates = [self._outcome_row_to_dict(r) for r in rows]
        target = _file_stem_token(file_name)
        if target:
            for cand in candidates:
                if _file_stem_token(cand.get("file_name")) == target:
                    return cand
        if len(candidates) == 1:
            return candidates[0]
        return None

    def _resolve_row_locked(
        self,
        row_id: int,
        outcome: dict[str, Any],
        new_job_id: str | None = None,
    ) -> None:
        """Update an existing outcome row in place.  Caller holds the lock.

        ``created_at`` is deliberately preserved — for a row opened at
        print start it is the START time, which is what "your print
        finished while Kiln wasn't watching" surfaces need.

        ``print_error`` COALESCEs like every other refinement here, so the
        code an ending carried survives the pending row it resolves: that
        row was opened at print START, before any fault existed, and is the
        row a hook-observed ending adopts rather than inserting beside.
        Dropping it there would have thrown the evidence away on the exact
        path that produces almost all of it.
        """
        if new_job_id:
            self._conn.execute(
                "UPDATE print_outcomes SET job_id = ? WHERE id = ?",
                (new_job_id, row_id),
            )
        # The identity the START stamped is the identity: a later record
        # fills only what is still blank (COALESCE(col, ?)), so re-pointing
        # a label at another machine, or a caller naming the wrong version,
        # never relabels a print that already knew what it was.  The ending
        # is stamped ONCE, on the first move to a decided word; a person's
        # answer days later does not move it.
        prior = self._conn.execute(
            "SELECT determined_by, outcome, note_by FROM print_outcomes WHERE id = ?", (row_id,)
        ).fetchone()
        prior_by = prior[0] if prior else None
        prior_outcome = prior[1] if prior else None
        prior_note_by = prior[2] if prior else None
        prior_decided = prior_outcome not in self.UNRESOLVED_OUTCOMES
        determined_by = outcome.get("determined_by")
        terminal = outcome["outcome"] not in self.UNRESOLVED_OUTCOMES
        identity = list(self._identity_values(outcome))
        if identity[6] is None and terminal:
            identity[6] = time.time()
        # A weaker source never contradicts a decided row: a reconnect's
        # inference arriving after the person answered must not turn their
        # "it worked" into "failed" under their own name, nor relabel it a
        # guess.  Only blanks are filled.  A pending row's ``observed``
        # means "a watcher is on it", not a verdict, so whoever settles it
        # says how.
        if (
            prior_decided
            and prior_by
            and determined_by
            and self.DETERMINED_BY_RANK.get(prior_by, 0)
            > self.DETERMINED_BY_RANK.get(determined_by, 0)
        ):
            self._conn.execute(
                """UPDATE print_outcomes
                   SET version_id = COALESCE(version_id, ?),
                       design_id = COALESCE(design_id, ?),
                       branch_id = COALESCE(branch_id, ?),
                       machine_fingerprint = COALESCE(machine_fingerprint, ?),
                       printer_model = COALESCE(printer_model, ?),
                       nozzle_diameter_mm = COALESCE(nozzle_diameter_mm, ?),
                       account_sync_id = COALESCE(account_sync_id, ?)
                   WHERE id = ?""",
                (*identity[:6], identity[7], row_id),
            )
            # The ending was held, so an agent's note is held with it; a
            # person's words land whatever the ending did (kiln.outcome_note).
            self._write_note_locked(row_id, outcome, prior_note_by, ending_taken=False)
            self._conn.commit()
            return
        self._conn.execute(
            """UPDATE print_outcomes
               SET outcome = ?, quality_grade = COALESCE(?, quality_grade),
                   failure_mode = COALESCE(?, failure_mode),
                   settings = COALESCE(?, settings),
                   environment = COALESCE(?, environment),
                   material_type = COALESCE(?, material_type),
                   file_hash = COALESCE(?, file_hash),
                   agent_id = COALESCE(?, agent_id),
                   determined_by = COALESCE(?, determined_by),
                   print_error = COALESCE(?, print_error),
                   version_id = COALESCE(version_id, ?),
                   design_id = COALESCE(design_id, ?),
                   branch_id = COALESCE(branch_id, ?),
                   machine_fingerprint = COALESCE(machine_fingerprint, ?),
                   printer_model = COALESCE(printer_model, ?),
                   nozzle_diameter_mm = COALESCE(nozzle_diameter_mm, ?),
                   ended_at = COALESCE(ended_at, ?),
                   account_sync_id = COALESCE(account_sync_id, ?)
               WHERE id = ?""",
            (
                outcome["outcome"],
                outcome.get("quality_grade"),
                outcome.get("failure_mode"),
                json.dumps(outcome["settings"]) if outcome.get("settings") else None,
                json.dumps(outcome["environment"]) if outcome.get("environment") else None,
                outcome.get("material_type"),
                outcome.get("file_hash"),
                outcome.get("agent_id"),
                determined_by,
                normalize_print_error(outcome.get("print_error")),
                *identity,
                row_id,
            ),
        )
        self._write_note_locked(row_id, outcome, prior_note_by, ending_taken=True)
        if outcome.get("kept") == "local":
            self._conn.execute(
                "UPDATE print_outcomes SET kept = 'local' WHERE id = ? AND kept IS NULL", (row_id,)
            )
        self._conn.commit()

    def _write_note_locked(
        self, row_id: int, outcome: dict[str, Any], prior_note_by: str | None, *, ending_taken: bool
    ) -> None:
        """Land the arriving note on *row_id* under the one rule
        (:func:`kiln.outcome_note.note_lands`).  Caller holds the lock and
        commits; the note was cleaned and its label checked at the door."""
        from kiln.outcome_note import note_lands

        note = outcome.get("notes")
        if not note:
            return
        if not note_lands(outcome.get("note_by"), prior_note_by, ending_taken=ending_taken):
            return
        self._conn.execute(
            "UPDATE print_outcomes SET notes = ?, note_by = ? WHERE id = ?",
            (note, outcome.get("note_by"), row_id),
        )

    def _identity_values(self, outcome: dict[str, Any]) -> tuple[Any, ...]:
        """The identity columns' values, in roster order, blanks as NULL."""
        out: list[Any] = []
        for name in self.PRINT_OUTCOME_IDENTITY_COLUMNS:
            value = outcome.get(name)
            if name in ("nozzle_diameter_mm", "ended_at"):
                value = (
                    float(value)
                    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0
                    else None
                )
            elif isinstance(value, (str, int)) and not isinstance(value, bool):
                value = str(value).strip() or None
            else:
                value = None
            out.append(value)
        return tuple(out)

    def open_pending_outcome(
        self,
        job_id: str,
        printer_name: str,
        file_name: str | None = None,
        material_type: str | None = None,
        identity: dict[str, Any] | None = None,
    ) -> int | None:
        """Open a ``pending`` outcome row at print START.

        Written the moment a print starts — the one event Kiln always
        sees, because Kiln initiates it — so the record never depends on
        a process still being alive when the print ends.  Returns the
        row id, or ``None`` when a row for ``job_id`` already exists.

        *identity* carries what is known at the start and never again
        this cheaply: the version and design being printed (when the
        caller named them), the machine's fingerprint and model, and the
        nozzle in it.  Its ``lineage_id``, the slice being printed, helps say
        whose the print is (:func:`kiln.print_accounts.whose`), and its
        ``asked_from`` which AI app asked for it
        (:mod:`kiln.print_asked_from`).  Any other key is ignored.
        """
        row: dict[str, Any] = {
            "job_id": job_id,
            "printer_name": printer_name,
            "file_name": file_name,
            "material_type": material_type,
            "outcome": "pending",
            "agent_id": "auto",
            "notes": "opened at print start; outcome not yet known",
        }
        for name in (*self.PRINT_OUTCOME_IDENTITY_COLUMNS, "lineage_id", "asked_from"):
            if identity and identity.get(name) not in (None, ""):
                row[name] = identity[name]
        try:
            return self.save_print_outcome(row)
        except ValueError:
            return None

    def set_outcome_estimate(self, job_id: str, seconds: float) -> bool:
        """Write the slicer's time for the print *job_id* names, once.

        The start's own figure: a row that already carries one keeps it.
        Returns whether a row took it.
        """
        return self._set_print_time("estimated_seconds", job_id, seconds)

    def set_outcome_plate(self, job_id: str, plate_number: int) -> bool:
        """Write which plate the print *job_id* names printed, once.  Returns
        whether a row took it."""
        if not job_id or isinstance(plate_number, bool) or not isinstance(plate_number, int) or plate_number < 1:
            return False
        with self._write_lock:
            cur = self._conn.execute(
                "UPDATE print_outcomes SET plate_number = ? WHERE job_id = ? AND plate_number IS NULL",
                (plate_number, job_id),
            )
            self._conn.commit()
            return bool(getattr(cur, "rowcount", 0))

    def running_print(
        self,
        printer_names: list[str],
        machine_fingerprint: str | None = None,
    ) -> dict[str, Any] | None:
        """The newest print Kiln started that is still open on this machine:
        its job id, file name and the plate it printed, or ``None``."""
        clauses = []
        params: list[Any] = []
        if machine_fingerprint:
            clauses.append("machine_fingerprint = ?")
            params.append(machine_fingerprint)
        names = [n for n in printer_names if n]
        if names:
            clauses.append(f"printer_name IN ({', '.join('?' for _ in names)})")
            params.extend(names)
        if not clauses:
            return None
        row = self._conn.execute(
            "SELECT job_id, file_name, plate_number FROM print_outcomes "
            f"WHERE ({' OR '.join(clauses)}) AND outcome = 'pending' ORDER BY created_at DESC LIMIT 1",
            params,
        ).fetchone()
        return dict(row) if row is not None else None

    def newest_print(
        self,
        printer_names: list[str],
        machine_fingerprint: str | None = None,
    ) -> dict[str, Any] | None:
        """The whole row of the last print started on this machine, whatever
        its ending, or ``None``.  With *machine_fingerprint* a row of another
        machine is never answered: a row counts by the machine it names, and
        by one of *printer_names* only when it names no machine."""
        names = [n for n in printer_names if n]
        marks = ", ".join("?" for _ in names)
        if machine_fingerprint and names:
            where = f"machine_fingerprint = ? OR (machine_fingerprint IS NULL AND printer_name IN ({marks}))"
        elif machine_fingerprint:
            where = "machine_fingerprint = ?"
        elif names:
            where = f"printer_name IN ({marks})"
        else:
            return None
        row = self._conn.execute(
            f"SELECT * FROM print_outcomes WHERE {where} ORDER BY created_at DESC, id DESC LIMIT 1",
            [*([machine_fingerprint] if machine_fingerprint else []), *names],
        ).fetchone()
        return self._outcome_row_to_dict(row) if row is not None else None

    def record_print_seconds(
        self, job_id: str, seconds: float, printer_names: list[str] | None = None,
    ) -> bool:
        """Write how long the print that just ended under *job_id* really printed.

        *job_id* is the printer's job label, which is the file's name, so a
        reprint of a file ends under the label its first print's row holds.
        The row written is the newest settled one, without a length yet, that
        is that label's or (on one of *printer_names*) that file's.  Called
        only with a duration Kiln can vouch for (see
        ``kiln.printers.base._record_print_duration``); the first one wins,
        so a second door witnessing the same ending changes nothing.
        """
        if not job_id or isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not 0 < seconds < 1e7:
            return False
        names = [n for n in (printer_names or []) if n]
        where = "job_id = ?" + (f" OR printer_name IN ({', '.join('?' for _ in names)})" if names else "")
        target = _file_stem_token(job_id)
        with self._write_lock:
            rows = self._conn.execute(
                "SELECT id, job_id, file_name FROM print_outcomes "
                f"WHERE ({where}) AND print_seconds IS NULL AND outcome NOT IN ('pending', 'unknown') "
                "ORDER BY COALESCE(ended_at, created_at) DESC LIMIT 10",
                (job_id, *names),
            ).fetchall()
            for row in rows:
                if row[1] == job_id or (target and _file_stem_token(row[2]) == target):
                    self._conn.execute(
                        "UPDATE print_outcomes SET print_seconds = ? WHERE id = ?", (float(seconds), row[0])
                    )
                    self._conn.commit()
                    return True
        return False

    def open_as_sliced_record(self, job_id: str) -> bool:
        """Mark the print *job_id* names as watched from its start, with no
        reason yet that it did not run as sliced (``[]``), once."""
        if not job_id:
            return False
        with self._write_lock:
            cur = self._conn.execute(
                "UPDATE print_outcomes SET not_as_sliced = '[]' WHERE job_id = ? AND not_as_sliced IS NULL",
                (job_id,),
            )
            self._conn.commit()
            return bool(getattr(cur, "rowcount", 0))

    def note_not_as_sliced(
        self,
        kind: str,
        seen_by: str,
        *,
        job_id: str | None = None,
        printer_names: list[str] | None = None,
        machine_fingerprint: str | None = None,
    ) -> bool:
        """Add one reason the print did not run as sliced: onto the row
        *job_id* names, else onto the newest open (``pending``) print of the
        machine (its fingerprint, else any of *printer_names*).  A reason
        already there is not added twice.  Returns whether a row took it."""
        if not kind or not seen_by:
            return False
        if job_id:
            where, params = "job_id = ?", [job_id]
        else:
            clauses: list[str] = []
            params = []
            if machine_fingerprint:
                clauses.append("machine_fingerprint = ?")
                params.append(machine_fingerprint)
            names = [n for n in (printer_names or []) if n]
            if names:
                clauses.append(f"printer_name IN ({', '.join('?' for _ in names)})")
                params.extend(names)
            if not clauses:
                return False
            where = f"({' OR '.join(clauses)}) AND outcome = 'pending'"
        with self._write_lock:
            row = self._conn.execute(
                f"SELECT id, not_as_sliced FROM print_outcomes WHERE {where} ORDER BY created_at DESC LIMIT 1",
                params,
            ).fetchone()
            if row is None:
                return False
            try:
                reasons = json.loads(row[1]) if row[1] else []
                if not isinstance(reasons, list):
                    reasons = []
            except (TypeError, ValueError):
                reasons = []
            entry = {"kind": kind, "seen_by": seen_by}
            if entry in reasons:
                return False
            reasons.append(entry)
            self._conn.execute(
                "UPDATE print_outcomes SET not_as_sliced = ? WHERE id = ?", (json.dumps(reasons), row[0])
            )
            self._conn.commit()
            return True

    def set_outcome_slicer(self, job_id: str, name: str, version: str | None) -> bool:
        """Write which slicer made the file the print *job_id* names, once.

        The start's own reading of its file: a row that already names a
        slicer keeps it.  Returns whether a row took it.
        """
        if not job_id or not isinstance(name, str) or not name.strip():
            return False
        with self._write_lock:
            cur = self._conn.execute(
                "UPDATE print_outcomes SET slicer_name = ?, slicer_version = ? "
                "WHERE job_id = ? AND slicer_name IS NULL",
                (name.strip(), version.strip() if isinstance(version, str) and version.strip() else None, job_id),
            )
            self._conn.commit()
            return bool(getattr(cur, "rowcount", 0))

    def set_outcome_evidence(self, job_id: str, column: str, value: str) -> bool:
        """Write one of a start's own facts (:attr:`START_EVIDENCE_COLUMNS`)
        onto the print *job_id* names, once: a row that already carries the
        fact keeps it.  Returns whether a row took it."""
        if column not in self.START_EVIDENCE_COLUMNS or not job_id:
            return False
        if not isinstance(value, str) or not value.strip():
            return False
        with self._write_lock:
            cur = self._conn.execute(
                f"UPDATE print_outcomes SET {column} = ? WHERE job_id = ? AND {column} IS NULL",
                (value.strip(), job_id),
            )
            self._conn.commit()
            return bool(getattr(cur, "rowcount", 0))

    def set_outcome_start_event(self, job_id: str, start_event_id: str) -> bool:
        """Write the start record the print *job_id* names began under, once.

        One start, one row: a row that already carries an id keeps it, and an
        id another row holds is not written again.  Returns whether a row
        took it.
        """
        from kiln.print_consent import as_start_event_id

        event_id = as_start_event_id(start_event_id)
        if not job_id or not event_id:
            return False
        with self._write_lock:
            held = self._conn.execute(
                "SELECT 1 FROM print_outcomes WHERE start_event_id = ? LIMIT 1", (event_id,)
            ).fetchone()
            if held is not None:
                return False
            cur = self._conn.execute(
                "UPDATE print_outcomes SET start_event_id = ? WHERE job_id = ? AND start_event_id IS NULL",
                (event_id, job_id),
            )
            self._conn.commit()
            return bool(getattr(cur, "rowcount", 0))

    def record_reached_plastic(
        self, printer_name: str, job_label: str | None, reached: bool, *, settled: bool = False,
    ) -> bool:
        """Write whether plastic was laid before the print ending under
        *job_label* on *printer_name* ended.

        With *settled* false the row is the open (``pending``) one this
        ending belongs to, matched as an arriving ending is; with *settled*
        true it is a row under that label or file that this ending settled
        within :attr:`PROGRESS_JUST_ENDED_S`, whatever word it took.  A row
        that already says keeps what it says.  Returns whether a row took it.
        """
        if not printer_name or not isinstance(reached, bool):
            return False
        with self._write_lock:
            row_id = None
            if not settled:
                match = self._match_pending_locked(printer_name, job_label)
                if match is not None:
                    row_id = match["id"]
            else:
                target = _file_stem_token(job_label)
                rows = self._conn.execute(
                    "SELECT id, job_id, file_name FROM print_outcomes "
                    "WHERE printer_name = ? AND outcome <> 'pending' "
                    "AND COALESCE(ended_at, created_at) >= ? "
                    "ORDER BY COALESCE(ended_at, created_at) DESC LIMIT 5",
                    (printer_name, time.time() - self.PROGRESS_JUST_ENDED_S),
                ).fetchall()
                for row in rows:
                    if row[1] == job_label or (target and target in (
                        _file_stem_token(row[1]), _file_stem_token(row[2]),
                    )):
                        row_id = row[0]
                        break
            if row_id is None:
                return False
            cur = self._conn.execute(
                "UPDATE print_outcomes SET reached_plastic = ? WHERE id = ? AND reached_plastic IS NULL",
                (1 if reached else 0, row_id),
            )
            self._conn.commit()
            return bool(getattr(cur, "rowcount", 0))

    def set_outcome_material(self, job_id: str, facts: dict[str, Any]) -> bool:
        """Write how much plastic the print *job_id* names used
        (:func:`kiln.material_used.read`), once: a row that already says
        keeps what it says.  Returns whether a row took it."""
        from kiln.material_used import BASES

        basis = facts.get("material_basis") if isinstance(facts, dict) else None
        if not job_id or basis not in BASES:
            return False
        per = facts.get("material_grams_by_extruder")
        with self._write_lock:
            cur = self._conn.execute(
                "UPDATE print_outcomes SET material_grams = ?, material_basis = ?, material_label = ?, "
                "material_grams_by_extruder = ? WHERE job_id = ? AND material_basis IS NULL",
                (
                    facts.get("material_grams"),
                    basis,
                    facts.get("material_label"),
                    json.dumps(per) if isinstance(per, list) else None,
                    job_id,
                ),
            )
            self._conn.commit()
            return bool(getattr(cur, "rowcount", 0))

    def set_outcome_spools(self, job_id: str, said: dict[str, Any], plastic: str | None = None) -> bool:
        """Write what is said of the spools the print *job_id* names uses
        (:func:`kiln.print_filaments.note_start`), once: a row that already
        says keeps what it says.  *plastic* is the row's own when it has none.
        Returns whether a row took it."""
        with self._write_lock:
            cur = self._conn.execute(
                "UPDATE print_outcomes SET spools_said = ?, material_type = COALESCE(NULLIF(material_type, ''), ?) "
                "WHERE job_id = ? AND spools_said IS NULL",
                (json.dumps(said), plastic, job_id),
            )
            self._conn.commit()
            return bool(getattr(cur, "rowcount", 0))

    def clear_outcome_spools(self, row_id: int) -> None:
        """Forget what was said of the spools the print with row id *row_id* uses."""
        with self._write_lock:
            self._conn.execute("UPDATE print_outcomes SET spools_said = NULL WHERE id = ?", (row_id,))
            self._conn.commit()

    def _spools_said(self, row_id: int) -> dict[str, Any]:
        """What was said of the spools the print with row id *row_id* used."""
        held = self._conn.execute("SELECT spools_said FROM print_outcomes WHERE id = ?", (row_id,)).fetchone()
        return json.loads((held and held[0]) or "{}")

    def add_outcome_words(self, row_id: int, words: str, *, at: float) -> None:
        """Keep *words*, what the person says the print with row id *row_id*
        was made in, beside what was said of it before, show them until they
        are read (:func:`kiln.print_filaments.correct`), and owe the row to
        their account again.  What the account holds of its note stays known."""
        shown = {"said": words, "known_from": "what you said it was printed in"}
        with self._write_lock:
            said = self._spools_said(row_id)
            said["corrected"] = [*said.get("corrected", ()), {"said": words, "at": at}]
            self._conn.execute(
                # A state no push was sent in, so one on its way settles nothing.
                "UPDATE print_outcomes SET spools_said = ?, printed_with = ?, account_pushed_state = ? || "
                "COALESCE(SUBSTR(account_pushed_state, INSTR(account_pushed_state, '|')), '') WHERE id = ?",
                (json.dumps(said), json.dumps(shown), str(at), row_id),
            )
            self._conn.commit()

    def keep_outcome_made_in(
        self, row_id: int, made_in: dict[str, Any] | None, plastic: str | None, *, as_of: float, words_kept: bool,
    ) -> None:
        """Show *made_in*, what the print with row id *row_id* was made in
        (:func:`kiln.print_filaments.keep`), with *plastic* as the row's own;
        ``None`` shows nothing.  *as_of* is when the person last said what it
        was as the row went up: without *words_kept* those words are taken off
        the row, and any they said since are shown in place of this."""
        with self._write_lock:
            said = self._spools_said(row_id)
            corrected = said.pop("corrected", [])
            if not words_kept:
                corrected = [one for one in corrected if one["at"] != as_of]
                kept = {**said, "corrected": corrected} if corrected else said
                self._conn.execute(
                    "UPDATE print_outcomes SET spools_said = ? WHERE id = ?", (json.dumps(kept) if kept else None, row_id),
                )
            if not corrected or corrected[-1]["at"] <= as_of:
                self._conn.execute(
                    "UPDATE print_outcomes SET printed_with = ?, material_type = CASE WHEN ? THEN ? ELSE material_type END "
                    "WHERE id = ?",
                    (json.dumps(made_in) if made_in else None, made_in is not None, plastic, row_id),
                )
            self._conn.commit()
        self._share_again("id = ?", row_id)

    def finished_filament_weights(self, printer_names: list[str], machine_fingerprint: str | None) -> list[str]:
        """What each filament used (``material_grams_by_extruder``, as stored)
        in one machine's finished prints, newest first, at most 200."""
        names = [n for n in printer_names if n]
        clauses, params = [], []
        if machine_fingerprint:
            clauses.append("machine_fingerprint = ?")
            params.append(machine_fingerprint)
        if names:
            named = f"printer_name IN ({', '.join('?' for _ in names)})"
            # A row that names its machine is that machine's, whatever it is called.
            clauses.append(f"({named} AND machine_fingerprint IS NULL)" if machine_fingerprint else named)
            params.extend(names)
        if not clauses:
            return []
        rows = self._conn.execute(
            f"SELECT material_grams_by_extruder FROM print_outcomes WHERE ({' OR '.join(clauses)}) "
            "AND outcome = 'success' AND determined_by IN ('observed', 'user_reported') "
            "AND material_grams_by_extruder IS NOT NULL ORDER BY id DESC LIMIT 200",
            params,
        ).fetchall()
        return [str(row["material_grams_by_extruder"]) for row in rows]

    #: How long before a history entry's start its print's row may have
    #: opened, and how long after its start the row may open when the entry
    #: has no end (seconds).
    PRINT_MATCH_BEFORE_S = 120.0
    PRINT_MATCH_OPEN_S = 600.0

    def material_used_for_prints(self, prints: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        """The print row behind each history entry in *prints*, by the entry's
        ``key``: its material-use columns (:mod:`kiln.material_used`), what
        it was made in (:mod:`kiln.print_filaments`), the spool that fed it,
        its ending and how far it got.

        An entry names its own row by ``job_id`` when the row kept that id.
        Otherwise the row is the one on the entry's ``printer_name`` that
        opened between its ``started_at`` and its ``completed_at``, and that
        says something of its plastic; with several such rows, only the one
        whose file matches the entry's ``file_name`` is taken, and with no
        single match the entry gets none.  A row is given to one entry only.
        """
        columns = ", ".join(("id", "job_id", "printer_name", "file_name", "created_at", "outcome",
                             "spool_id", "progress_at_end", *self.MATERIAL_USE_COLUMNS, "printed_with"))
        out: dict[str, dict[str, Any]] = {}
        taken: set[int] = set()
        by_id: dict[str, dict[str, Any]] = {}
        ids = [p.get("job_id") for p in prints if isinstance(p.get("job_id"), str) and p.get("job_id")]
        for start in range(0, len(ids), 500):
            chunk = list(dict.fromkeys(ids[start:start + 500]))
            marks = ", ".join("?" for _ in chunk)
            for row in self._conn.execute(
                f"SELECT {columns} FROM print_outcomes WHERE job_id IN ({marks}) "
                "AND (material_basis IS NOT NULL OR printed_with IS NOT NULL) ORDER BY id ASC",
                chunk,
            ).fetchall():
                by_id[str(row["job_id"])] = self._outcome_row_to_dict(row)
        for entry in prints:
            key = entry.get("key")
            if not isinstance(key, str) or not key:
                continue
            row = by_id.get(str(entry.get("job_id") or ""))
            if row is None:
                row = self._print_row_in_window(entry, columns, taken)
            if row is not None and row["id"] not in taken:
                taken.add(row["id"])
                out[key] = row
        return out

    def _print_row_in_window(
        self, entry: dict[str, Any], columns: str, taken: set[int],
    ) -> dict[str, Any] | None:
        """The one print row :meth:`material_used_for_prints` takes for
        *entry* by its printer and times, or ``None``."""
        printer = entry.get("printer_name")
        began = entry.get("started_at")
        if not isinstance(printer, str) or not printer or isinstance(began, bool) \
                or not isinstance(began, (int, float)):
            return None
        ended = entry.get("completed_at")
        last = float(ended) if isinstance(ended, (int, float)) and not isinstance(ended, bool) and ended >= began \
            else float(began) + self.PRINT_MATCH_OPEN_S
        rows = [
            self._outcome_row_to_dict(r) for r in self._conn.execute(
                f"SELECT {columns} FROM print_outcomes WHERE printer_name = ? "
                "AND (material_basis IS NOT NULL OR printed_with IS NOT NULL) "
                "AND created_at BETWEEN ? AND ? ORDER BY created_at ASC",
                (printer, float(began) - self.PRINT_MATCH_BEFORE_S, last),
            ).fetchall()
        ]
        # Judged over every row in the window, taken or not: a row left over
        # because another entry claimed its neighbor is still a guess.
        if len(rows) != 1:
            target = _file_stem_token(entry.get("file_name"))
            rows = [r for r in rows if target and _file_stem_token(r.get("file_name")) == target]
        return rows[0] if len(rows) == 1 and rows[0]["id"] not in taken else None

    def record_progress_at_end(
        self,
        printer_names: list[str],
        job_label: str | None,
        *,
        fraction: float | None,
        layer: int | None,
        settled: bool = False,
    ) -> bool:
        """Write how far the print ending under *job_label* had got.

        *fraction* is the share complete (0..1) and *layer* the layer number;
        either may be ``None``.  With *settled* false the row is the open
        (``pending``) one this ending belongs to on one of *printer_names*,
        matched as an arriving ending is; with *settled* true it is a row
        under that label or file that ended within
        :attr:`PROGRESS_JUST_ENDED_S`.  A row that already carries either
        figure keeps both.  Returns whether a row took the reading.
        """
        names = [n for n in (printer_names or []) if n]
        if not names:
            return False
        share = None
        if isinstance(fraction, (int, float)) and not isinstance(fraction, bool) and 0.0 <= fraction <= 1.0:
            share = float(fraction)
        layer_no = None
        if isinstance(layer, int) and not isinstance(layer, bool) and 0 <= layer < 10_000_000:
            layer_no = int(layer)
        if share is None and layer_no is None:
            return False
        with self._write_lock:
            row_id = None
            if not settled:
                for name in names:
                    match = self._match_pending_locked(name, job_label)
                    if match is not None:
                        row_id = match["id"]
                        break
            else:
                target = _file_stem_token(job_label)
                marks = ", ".join("?" for _ in names)
                rows = self._conn.execute(
                    "SELECT id, job_id, file_name FROM print_outcomes "
                    f"WHERE printer_name IN ({marks}) AND outcome NOT IN ('pending', 'unknown') "
                    "AND ended_at IS NOT NULL AND ended_at >= ? ORDER BY ended_at DESC LIMIT 5",
                    (*names, time.time() - self.PROGRESS_JUST_ENDED_S),
                ).fetchall()
                for row in rows:
                    if row[1] == job_label or (target and target in (
                        _file_stem_token(row[1]), _file_stem_token(row[2]),
                    )):
                        row_id = row[0]
                        break
            if row_id is None:
                return False
            cur = self._conn.execute(
                "UPDATE print_outcomes SET progress_at_end = ?, layer_at_end = ? "
                "WHERE id = ? AND progress_at_end IS NULL AND layer_at_end IS NULL",
                (share, layer_no, row_id),
            )
            self._conn.commit()
            return bool(getattr(cur, "rowcount", 0))

    def set_outcome_part(self, job_id: str, lineage_id: str | None, part_source: str | None) -> bool:
        """Write which part the print *job_id* names is a print of, once.

        The start's own answer (``kiln.print_lineage.resolve``): a row that
        already carries one keeps it.  Returns whether a row took it.
        """
        if not job_id or not isinstance(lineage_id, str) or not lineage_id.strip():
            return False
        with self._write_lock:
            cur = self._conn.execute(
                "UPDATE print_outcomes SET lineage_id = ?, part_source = ? "
                "WHERE job_id = ? AND lineage_id IS NULL",
                (lineage_id.strip(), part_source if isinstance(part_source, str) and part_source else None, job_id),
            )
            self._conn.commit()
            return bool(getattr(cur, "rowcount", 0))

    def prints_without_a_design(self, *, limit: int = 300) -> list[dict[str, Any]]:
        """The newest settled prints whose row names neither a version nor a
        design (:mod:`kiln.print_links`).  Read under the lock a close takes,
        so the connection is never closed while this read is in flight."""
        with self._write_lock:
            rows = self._conn.execute(
                "SELECT * FROM print_outcomes WHERE outcome <> 'pending' "
                "AND COALESCE(version_id, '') = '' AND COALESCE(design_id, '') = '' "
                "ORDER BY created_at DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [self._outcome_row_to_dict(r) for r in rows]

    def name_the_design_printed(
        self, row_id: int, *, design_id: str, version_id: str | None = None, lineage_id: str | None = None,
    ) -> bool:
        """Write which design, and which version when it is known, a print
        without either was of; returns whether the row took it.  A row that
        names one keeps it.  The account is owed the row again: what it holds
        of this print names nothing."""
        with self._write_lock:
            cur = self._conn.execute(
                "UPDATE print_outcomes SET design_id = ?, version_id = ?, "
                "lineage_id = COALESCE(lineage_id, ?), account_pushed_state = NULL "
                "WHERE id = ? AND COALESCE(version_id, '') = '' AND COALESCE(design_id, '') = ''",
                (design_id, version_id or None, lineage_id, row_id),
            )
            self._conn.commit()
            return bool(getattr(cur, "rowcount", 0))

    def _set_print_time(self, column: str, job_id: str, seconds: float) -> bool:
        if column not in self.PRINT_TIME_COLUMNS or not job_id:
            return False
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not 0 < seconds < 1e7:
            return False
        with self._write_lock:
            cur = self._conn.execute(
                f"UPDATE print_outcomes SET {column} = ? WHERE job_id = ? AND {column} IS NULL",
                (float(seconds), job_id),
            )
            self._conn.commit()
            return bool(getattr(cur, "rowcount", 0))

    def print_time_rows(
        self,
        printer_names: list[str],
        machine_fingerprint: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """This machine's finished prints that carry both times, newest first.

        Only ``success``: a cancelled or failed print stopped short of the
        time it was estimated for.  The machine is its fingerprint when the
        rows carry one, else any of its registered names.
        """
        clauses = []
        params: list[Any] = []
        if machine_fingerprint:
            clauses.append("machine_fingerprint = ?")
            params.append(machine_fingerprint)
        names = [n for n in printer_names if n]
        if names:
            clauses.append(f"printer_name IN ({', '.join('?' for _ in names)})")
            params.extend(names)
        if not clauses:
            return []
        params.append(int(limit))
        rows = self._conn.execute(
            "SELECT job_id, printer_name, estimated_seconds, print_seconds, created_at, ended_at, not_as_sliced "
            f"FROM print_outcomes WHERE ({' OR '.join(clauses)}) AND outcome = 'success' "
            "AND estimated_seconds IS NOT NULL AND print_seconds IS NOT NULL "
            "ORDER BY COALESCE(ended_at, created_at) DESC LIMIT ?",
            params,
        ).fetchall()
        return [dict(r) for r in rows]

    def running_print_estimate(
        self,
        printer_names: list[str],
        machine_fingerprint: str | None = None,
    ) -> dict[str, Any] | None:
        """The print Kiln started that is still open on this machine, with
        the slicer's time for it, or ``None``."""
        clauses = []
        params: list[Any] = []
        if machine_fingerprint:
            clauses.append("machine_fingerprint = ?")
            params.append(machine_fingerprint)
        names = [n for n in printer_names if n]
        if names:
            clauses.append(f"printer_name IN ({', '.join('?' for _ in names)})")
            params.extend(names)
        if not clauses:
            return None
        row = self._conn.execute(
            "SELECT job_id, printer_name, file_name, estimated_seconds, created_at, not_as_sliced "
            f"FROM print_outcomes WHERE ({' OR '.join(clauses)}) AND outcome = 'pending' "
            "AND estimated_seconds IS NOT NULL ORDER BY created_at DESC LIMIT 1",
            params,
        ).fetchone()
        return dict(row) if row is not None else None

    def list_unresolved_outcomes(
        self,
        printer_name: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Return pending/unknown rows — prints still owed an answer.

        These are the prints that started (or ended unseen) while no
        Kiln process was watching.  Surfaced so the next session can ask
        the human, who is holding the part and can settle what the
        machine could not.  A job known only from the printer's own log is
        never one: Kiln had no part in it.
        """
        clauses = ["outcome IN ('pending', 'unknown')", f"COALESCE(determined_by, '') <> '{PRINTER_LOG}'"]
        params: list[Any] = []
        if printer_name:
            clauses.append("printer_name = ?")
            params.append(printer_name)
        params.append(limit)
        rows = self._conn.execute(
            f"SELECT * FROM print_outcomes WHERE {' AND '.join(clauses)} "
            "ORDER BY created_at DESC LIMIT ?",
            params,
        ).fetchall()
        return [self._outcome_row_to_dict(r) for r in rows]

    #: How long after an ending the person is still asked about it.
    STOP_ASK_WINDOW_S = 14 * 24 * 3600

    def list_endings_to_ask_about(
        self,
        printer_name: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Recent prints whose ending owes the person a question nobody has
        asked yet (``kiln.failure_vocabulary.ending_wants_a_question``): the
        printer stopped it and named no cause, or someone stopped it; and an
        experimental print the person has not reported on
        (``kiln.ending_question.experiment_owes``).  Only the person knows
        how the part came out."""
        from kiln.ending_question import experiment_owes
        from kiln.failure_vocabulary import FAILED_OUTCOMES, ending_wants_a_question

        words = [*sorted(FAILED_OUTCOMES), "cancelled"]
        marks = ", ".join("?" for _ in words)
        # An experimental print is asked about however it ended.
        clauses = [f"(outcome IN ({marks}) OR experiment IS NOT NULL)", "stop_reason_asked IS NULL",
                   "COALESCE(ended_at, created_at) >= ?"]
        params: list[Any] = [*words, time.time() - self.STOP_ASK_WINDOW_S]
        if printer_name:
            clauses.append("printer_name = ?")
            params.append(printer_name)
        rows = self._conn.execute(
            f"SELECT * FROM print_outcomes WHERE {' AND '.join(clauses)} "
            "ORDER BY created_at DESC",
            params,
        ).fetchall()
        out = []
        for raw in rows:
            row = self._outcome_row_to_dict(raw)
            if (
                ending_wants_a_question(row.get("outcome"), row.get("failure_mode"), row.get("determined_by"))
                or experiment_owes(row)
            ):
                out.append(row)
                if len(out) >= limit:
                    break
        return out

    def latest_outcome_row(self, printer_name: str) -> dict[str, Any] | None:
        """The newest print row on *printer_name*, whatever its ending."""
        raw = self._conn.execute(
            "SELECT * FROM print_outcomes WHERE printer_name = ? ORDER BY created_at DESC LIMIT 1",
            (printer_name,),
        ).fetchone()
        return self._outcome_row_to_dict(raw) if raw is not None else None

    def mark_ending_asked(self, job_id: str) -> dict[str, Any] | None:
        """Record that the person was asked about *job_id*'s ending and had
        nothing to add, and return the row, or ``None`` when there is no such
        print or its ending owes no question.  The ending is not touched; the
        row is owed to the account again so the answer follows it there."""
        from kiln.failure_vocabulary import ending_wants_a_question

        with self._write_lock:
            raw = self._conn.execute(
                "SELECT * FROM print_outcomes WHERE job_id = ? ORDER BY created_at DESC LIMIT 1",
                (job_id,),
            ).fetchone()
            if raw is None:
                return None
            row = self._outcome_row_to_dict(raw)
            from kiln.ending_question import experiment_owes

            if not (
                ending_wants_a_question(row.get("outcome"), row.get("failure_mode"), row.get("determined_by"))
                or experiment_owes(row)
            ):
                return None
            self._conn.execute(
                "UPDATE print_outcomes SET stop_reason_asked = COALESCE(stop_reason_asked, ?), "
                "account_pushed_state = NULL WHERE id = ?",
                (time.time(), row["id"]),
            )
            self._conn.commit()
        self._printer_checkin_soon(row.get("printer_name"))
        return self.get_print_outcome(job_id)

    #: The setting that held the owed deletes with no account to each
    #: (:meth:`_migrate_account_forgets` empties it).
    FORGET_OWED_SETTING = "account_forget_owed"

    def _migrate_account_forgets(self) -> None:
        """Take over the deletes :data:`FORGET_OWED_SETTING` holds.  Whose
        account owes each is not on record, so none is written down for it."""
        raw = self.get_setting(self.FORGET_OWED_SETTING)
        if not raw:
            return
        try:
            old = json.loads(raw)
        except ValueError:
            old = {}
        old = old if isinstance(old, dict) else {}
        with self._write_lock:
            self._owe_forgets(
                (kind, item, "") for kind, key in (("print", "ids"), ("design", "designs"))
                for item in old.get(key) or [] if isinstance(item, str) and item
            )
            self._conn.execute("DELETE FROM settings WHERE key = ?", (self.FORGET_OWED_SETTING,))
            self._conn.commit()

    def _owe_forgets(self, owed: Iterable[tuple[str, str, str]]) -> None:
        """Write down each ``(kind, id, account)`` as owed a delete, in the
        caller's own transaction.  Each time it is owed it has a new nonce,
        so the answer to an ask that was made before settles nothing
        (:meth:`forget_taken`); one for any account is asked of every one
        again."""
        import uuid

        for kind, item, account in owed:
            self._conn.execute(
                "DELETE FROM account_forgets WHERE kind = ? AND item_id = ? AND account = ?", (kind, item, account),
            )
            if not account:
                self._conn.execute("DELETE FROM account_forgets WHERE kind = 'asked' AND item_id = ?", (item,))
            self._conn.execute(
                "INSERT INTO account_forgets (kind, item_id, account, nonce) VALUES (?, ?, ?, ?)",
                (kind, item, account, uuid.uuid4().hex),
            )

    def forget_prints(self, *, job_id: str | None = None, design_id: str | None = None, account: str = "") -> int:
        """Delete prints from this computer's history: the one *job_id*
        names, or every print of *design_id*.  Returns how many rows went.

        What is then owed is written down in the same step
        (:meth:`forget_owed`): each deleted print, by its random account id,
        by every account it was sent to, or by any account when nobody wrote
        down which (:mod:`kiln.print_accounts`).  *account* is the one signed
        in here as the person asks (its code): it alone is asked to forget
        every print of *design_id*, wherever they were printed."""
        if not job_id and not design_id:
            return 0
        where, args = ("job_id = ?", (job_id,)) if job_id else ("design_id = ?", (design_id,))
        with self._write_lock:
            # Written to before they are read, so that until this step is
            # done no other Kiln on this computer writes that one is going
            # somewhere (going_to_account).
            self._conn.execute(f"UPDATE print_outcomes SET account_sent_to = account_sent_to WHERE {where}", args)
            rows = self._conn.execute(
                f"SELECT account_sync_id, account_sent_to, id, created_at FROM print_outcomes WHERE {where}", args,
            ).fetchall()
            owed = [("print", r[0], went_to) for r in rows if r[0] for went_to in self._went_to(r[1])]
            if design_id and account:
                owed.append(("design", design_id, account))
            self._conn.execute(f"DELETE FROM print_outcomes WHERE {where}", args)
            if job_id:
                self._conn.execute("DELETE FROM print_history WHERE job_id = ?", (job_id,))
            self._owe_forgets(owed)
            self._conn.commit()
        try:
            from kiln.community_outbox import forget_prints

            forget_prints([{"id": r[2], "created_at": r[3]} for r in rows])
        except Exception:  # noqa: BLE001 -- the print itself is forgotten
            logger.debug("what was shared of a forgotten print was not dropped", exc_info=True)
        return len(rows)

    @staticmethod
    def _went_to(sent_to: str | None) -> set[str]:
        """The accounts a print that has an id there went to, from its row's
        ``account_sent_to``; ``""`` stands for any account: the row says that
        it went and not where, or has an id and says neither."""
        went = set((sent_to or "").split())
        return {""} if not went or print_accounts.SOMEWHERE in went else went

    def forget_owed(self, account: str, limit: int = 200) -> dict[str, dict[str, str]]:
        """What to ask *account* (its code) to forget now, at most *limit* of
        each: ``{"ids": {...}, "designs": {...}}``, each id with the nonce it
        is owed under, which :meth:`forget_taken` is handed back.  The deletes
        it owes, and each print whose account is not on record that it was not
        asked about before.  Nothing for a sign-in that names no account."""
        if not account:
            return {"ids": {}, "designs": {}}
        ids = self._conn.execute(
            "SELECT item_id, nonce FROM account_forgets AS owed WHERE kind = 'print' AND (account = ? OR (account = '' "
            "AND NOT EXISTS (SELECT 1 FROM account_forgets AS was WHERE was.kind = 'asked' "
            "AND was.item_id = owed.item_id AND was.account = ?))) ORDER BY item_id LIMIT ?",
            (account, account, limit),
        ).fetchall()
        designs = self._conn.execute(
            "SELECT item_id, nonce FROM account_forgets WHERE kind = 'design' AND account = ? ORDER BY item_id LIMIT ?",
            (account, limit),
        ).fetchall()
        return {"ids": {r[0]: r[1] for r in ids}, "designs": {r[0]: r[1] for r in designs}}

    def forget_taken(self, account: str, ids: dict[str, str], designs: dict[str, str]) -> None:
        """*account* answered for these, as :meth:`forget_owed` gave them:
        what it owed it owes no longer, and a print whose account is not on
        record is not asked of it again.  One owed again since it was asked
        for has another nonce, and stays owed."""
        with self._write_lock:
            for item, nonce in ids.items():
                self._conn.execute(
                    "INSERT OR IGNORE INTO account_forgets (kind, item_id, account, nonce) "
                    "SELECT 'asked', item_id, ?, nonce FROM account_forgets "
                    "WHERE kind = 'print' AND item_id = ? AND account = '' AND nonce = ?",
                    (account, item, nonce),
                )
            for kind, items in (("print", ids), ("design", designs)):
                for item, nonce in items.items():
                    self._conn.execute(
                        "DELETE FROM account_forgets WHERE kind = ? AND item_id = ? AND account = ? AND nonce = ?",
                        (kind, item, account, nonce),
                    )
            self._conn.commit()

    def clear_print_note(self, job_id: str) -> dict[str, Any] | None:
        """Delete the note on *job_id*'s print and return the row as it now
        stands, or ``None`` when there is no such print.  Only a labelled note
        (the person's or their agent's) is a note to delete; a system string
        on the row (a hook's "auto-recorded ...") is bookkeeping and stays.
        The ending is not touched.  The courier sends the delete to the
        account on its next push (:mod:`kiln.outcome_courier`)."""
        with self._write_lock:
            row = self._conn.execute(
                "SELECT id, note_by FROM print_outcomes WHERE job_id = ? ORDER BY created_at DESC LIMIT 1",
                (job_id,),
            ).fetchone()
            if row is None:
                return None
            if row[1]:
                self._conn.execute(
                    "UPDATE print_outcomes SET notes = NULL, note_by = NULL WHERE id = ?", (row[0],)
                )
                self._conn.commit()
        return self.get_print_outcome(job_id)

    def get_print_outcome(self, job_id: str) -> dict[str, Any] | None:
        """Return the outcome record for *job_id*, or ``None``."""
        row = self._conn.execute(
            "SELECT * FROM print_outcomes WHERE job_id = ? ORDER BY created_at DESC LIMIT 1",
            (job_id,),
        ).fetchone()
        if row is None:
            return None
        return self._outcome_row_to_dict(row)

    # ------------------------------------------------------------------
    # The account's copy of a print row (kiln.outcome_courier)
    # ------------------------------------------------------------------

    @staticmethod
    def account_push_state(row: dict[str, Any]) -> str:
        """What the account must hold for *row* to be current: its word and
        who said it.  A row whose pushed state differs is owed again."""
        state = f"{row.get('outcome') or ''}|{row.get('determined_by') or ''}"
        if row.get("note_by"):
            # A labelled note is part of what the account holds; a system
            # string (no label) never goes up, so it never makes a row owed.
            state += f"|{row['note_by']}|{row.get('notes') or ''}"
        return state

    #: What an account can know a row by, beside the row's own id: a kept
    #: version, or a start left on Kiln's servers.
    _NAMES_A_VERSION_OR_A_START = "(COALESCE(version_id, '') <> '' OR COALESCE(start_event_id, '') <> '')"

    def outcomes_owed_to_account(
        self, limit: int = 200, *, account: str = "", leaving_out: Iterable[int] = (),
    ) -> list[dict[str, Any]]:
        """Rows whose current ending *account* (its code) has coming and has
        not taken, less the ids in *leaving_out*.

        The account's own prints (:mod:`kiln.print_accounts`): each one Kiln
        started while it was signed in here, and each it did not start that
        names a kept version or a start left on Kiln's servers.  Of the prints
        from before this computer wrote down whose each is, every one that
        names either and has gone to no account but this one.  A ``pending``
        row waits until it settles or goes ``unknown``; an ``unknown`` row
        goes as ``unknown``.  A sign-in that names no account has none coming.

        The rows that name a version or a start come first, oldest first,
        then the rest, newest first: a print the account does not take yet
        (:func:`kiln.outcome_courier.push_owed`) holds back no other.
        """
        if not account:
            return []
        named = self._NAMES_A_VERSION_OR_A_START
        out = ",".join(str(int(row_id)) for row_id in leaving_out) or "-1"
        owed, values = self._owed_to(account)
        rows = self._conn.execute(
            f"SELECT * FROM print_outcomes WHERE {owed} AND id NOT IN ({out}) "
            f"ORDER BY CASE WHEN {named} THEN 0 ELSE 1 END, "
            f"CASE WHEN {named} THEN created_at ELSE -created_at END LIMIT ?",
            (*values, limit),
        ).fetchall()
        return [{**self._outcome_row_to_dict(r), "spools_said": json.loads(r["spools_said"] or "null")} for r in rows]

    def _owed_to(self, account: str) -> tuple[str, tuple[Any, ...]]:
        """What a row meets when *account* (its code) has its current ending
        coming (:meth:`outcomes_owed_to_account`): the condition, and its
        values."""
        return (
            f"(account_at_start = ? OR ({self._NAMES_A_VERSION_OR_A_START} AND (account_at_start = ? "
            "OR (account_at_start IS NULL AND created_at < ? AND COALESCE(account_sent_to, ?) = ?)))) "
            "AND outcome <> 'pending' AND (kept IS NULL OR kept <> 'local') "
            "AND (account_pushed_state IS NULL OR account_pushed_state <> "
            "outcome || '|' || COALESCE(determined_by, '') || CASE WHEN note_by IS NULL THEN '' "
            "ELSE '|' || note_by || '|' || COALESCE(notes, '') END)",
            (account, print_accounts.NOT_STARTED_HERE + account, self._print_accounts_since(), account, account),
        )

    def going_to_account(self, row_ids: Iterable[int], account: str) -> dict[int, str]:
        """Write that the rows *row_ids* are being sent to *account* (its
        code), as they go: whatever comes of the send, that account may have
        them from now on (:mod:`kiln.print_accounts`).  Returns the id each is
        kept under there, for the rows that are still here and still owed to
        it (:meth:`outcomes_owed_to_account`); no other row may be sent.

        The look and the writing are one step: a print forgotten before it
        does not go, and one forgotten after it is owed a delete there
        (:meth:`forget_prints`)."""
        import uuid

        owed, values = self._owed_to(account)
        going: dict[int, str] = {}
        with self._write_lock:
            for row_id in row_ids:
                marked = self._conn.execute(
                    "UPDATE print_outcomes SET account_sync_id = COALESCE(NULLIF(account_sync_id, ''), ?), "
                    "account_sent_to = CASE WHEN ' ' || COALESCE(account_sent_to, '') || ' ' LIKE ? "
                    "THEN account_sent_to ELSE TRIM(COALESCE(account_sent_to, '') || ' ' || ?) END "
                    f"WHERE id = ? AND {owed}",
                    (uuid.uuid4().hex, f"% {account} %", account, row_id, *values),
                )
                if marked.rowcount:
                    (going[row_id],) = self._conn.execute(
                        "SELECT account_sync_id FROM print_outcomes WHERE id = ?", (row_id,)
                    ).fetchone()
            self._conn.commit()
        return going

    def owe_deletes_of_the_gone(self, sent: dict[int, str], account: str) -> None:
        """Owe *account* a delete of each print in *sent* (the row's id, and
        the id it is kept under there) that is no longer here: it was
        forgotten while it was being sent, and the account may have been asked
        to forget it before it had it."""
        with self._write_lock:
            for row_id, sync_id in sent.items():
                if self._conn.execute("SELECT 1 FROM print_outcomes WHERE id = ?", (row_id,)).fetchone() is None:
                    self._owe_forgets([("print", sync_id, account)])
            self._conn.commit()

    def prints_an_app_asked_for(self) -> list[dict[str, Any]]:
        """Every print sent to an account before whose row names the AI app
        that asked for it (:mod:`kiln.print_asked_from`)."""
        marks = ",".join("?" for _ in print_asked_from.NO_APP_ASKED)
        rows = self._conn.execute(
            f"SELECT * FROM print_outcomes WHERE account_pushed_state IS NOT NULL AND asked_from <> '' "
            f"AND asked_from NOT IN ({marks})",
            print_asked_from.NO_APP_ASKED,
        ).fetchall()
        return [self._outcome_row_to_dict(row) for row in rows]

    def owe_to_account_again(self, rows: Iterable[dict[str, Any]], *, because: str) -> None:
        """Owe *rows* to their account once more, though nothing about their
        endings changed: *because* takes the place of the ending in what each
        was last taken as.  What the account holds of a row's note stays
        known, and a row whose state moved since it was read is left alone."""
        with self._write_lock:
            for row in rows:
                was = str(row.get("account_pushed_state") or "")
                self._conn.execute(
                    "UPDATE print_outcomes SET account_pushed_state = ? WHERE id = ? AND account_pushed_state = ?",
                    (because + was[was.find("|"):] if "|" in was else because, row["id"], was),
                )
            self._conn.commit()

    def print_of_account(self, row_id: int, account: str) -> dict[str, Any] | None:
        """The row *row_id*, when it is a print Kiln started that is
        *account*'s own (its code; :mod:`kiln.print_accounts`)."""
        row = self._conn.execute(
            "SELECT * FROM print_outcomes WHERE id = ? AND account_at_start = ?", (row_id, account or None),
        ).fetchone()
        return self._outcome_row_to_dict(row) if row is not None else None

    def _print_accounts_since(self) -> float:
        """When this computer began to write down whose each print is; a time
        before every print when that cannot be read, so no print is taken for
        an older one."""
        try:
            return float(self.get_setting(print_accounts.SINCE_SETTING) or 0.0)
        except (TypeError, ValueError):
            return 0.0

    def _migrate_print_accounts(self) -> None:
        """The first time only: write down when this computer began to say
        whose each print is, and where each one sent by then went: to the
        account its row names, or somewhere nobody wrote down.

        One that has an id counts as sent, taken or not and ended or not: an
        account may have handed its start that id, and keep the print under
        it."""
        if self.get_setting(print_accounts.SINCE_SETTING) is not None:
            return
        with self._write_lock:
            sent = self._conn.execute(
                "SELECT id, account_at_start FROM print_outcomes WHERE account_sent_to IS NULL AND "
                "(account_pushed_state IS NOT NULL OR account_sync_id IS NOT NULL)"
            ).fetchall()
            for row_id, whose in sent:
                self._conn.execute(
                    "UPDATE print_outcomes SET account_sent_to = ? WHERE id = ? AND account_sent_to IS NULL",
                    (print_accounts.sent_unwritten(whose), row_id),
                )
            self._conn.execute(
                "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                (print_accounts.SINCE_SETTING, repr(time.time())),
            )
            self._conn.commit()

    def claim_account_sync_id(self, row_id: int) -> str:
        """The row's id on the account: kept if the start was handed one,
        minted once otherwise, and never changed after.  Having one says
        nothing about whose the print is or where it went
        (:mod:`kiln.print_accounts`).

        Not the job id: that starts as a placeholder and is swapped for the
        printer's own label (often the file's name) when the firmware reports
        it, and a file's name never goes to the account.
        """
        import uuid

        with self._write_lock:
            row = self._conn.execute(
                "SELECT account_sync_id FROM print_outcomes WHERE id = ?", (row_id,)
            ).fetchone()
            if row is not None and row[0]:
                return str(row[0])
            sync_id = uuid.uuid4().hex
            self._conn.execute(
                "UPDATE print_outcomes SET account_sync_id = ? "
                "WHERE id = ? AND account_sync_id IS NULL",
                (sync_id, row_id),
            )
            self._conn.commit()
            got = self._conn.execute(
                "SELECT account_sync_id FROM print_outcomes WHERE id = ?", (row_id,)
            ).fetchone()
            return str(got[0]) if got and got[0] else sync_id

    def keep_after_print_ask(self, sync_id: str, block_json: str) -> bool:
        """Keep the question the print sent to the account as *sync_id* owes
        the person (``kiln.after_print_question``).  A row already asked
        about keeps what it has.  ``True`` when a row took it."""
        with self._write_lock:
            cursor = self._conn.execute(
                "UPDATE print_outcomes SET after_print_ask = ? "
                "WHERE account_sync_id = ? AND after_print_shown IS NULL",
                (block_json, sync_id),
            )
            self._conn.commit()
            return cursor.rowcount > 0

    def mark_after_print_shown(self, row_id: int) -> None:
        """Record that the question kept on *row_id* was given."""
        with self._write_lock:
            self._conn.execute(
                "UPDATE print_outcomes SET after_print_shown = COALESCE(after_print_shown, ?) WHERE id = ?",
                (time.time(), row_id),
            )
            self._conn.commit()

    def list_after_print_asks(self, printer_name: str, limit: int = 5) -> list[dict[str, Any]]:
        """The prints on *printer_name* holding a question nobody has been
        given yet, newest first."""
        rows = self._conn.execute(
            "SELECT * FROM print_outcomes WHERE printer_name = ? AND after_print_ask IS NOT NULL "
            "AND after_print_shown IS NULL ORDER BY created_at DESC LIMIT ?",
            (printer_name, max(1, int(limit))),
        ).fetchall()
        return [self._outcome_row_to_dict(r) for r in rows]

    def mark_pushed_to_account(
        self, row_id: int, state: str, failure_mode: str | None = None, was: str | None = None,
    ) -> None:
        """Record that the account took *row_id* as it stood in *state*.

        *failure_mode* is the row's own as it was sent (``""`` for none), and
        *was* the state it was last taken in as it was read for that
        (``""`` for never): a row whose failure was named, or that was owed
        again, while it was on its way stays owed.
        """
        with self._write_lock:
            self._conn.execute(
                "UPDATE print_outcomes SET account_pushed_state = ? "
                "WHERE id = ? AND COALESCE(failure_mode, '') = COALESCE(?, failure_mode, '') "
                "AND COALESCE(account_pushed_state, '') = COALESCE(?, account_pushed_state, '')",
                (state, row_id, failure_mode, was),
            )
            self._conn.commit()

    def list_print_outcomes(
        self,
        printer_name: str | None = None,
        file_hash: str | None = None,
        outcome: str | None = None,
        limit: int = 50,
        include_all: bool = False,
        version_ids: list[str] | None = None,
        design_id: str | None = None,
        include_stops: bool = False,
        count_repair_excused: bool = False,
        witnessed_only: bool = False,
    ) -> list[dict[str, Any]]:
        """Return outcome records, optionally filtered.

        ``version_ids`` / ``design_id`` keep the prints of those versions or
        of that design: a version's print history read off the one row.

        By default only JUDGED endings are returned (a success, or a failed /
        partial ending that is a bad print: :func:`kiln.failure_vocabulary.ending_verdict`)
        — every rate and proven-settings consumer reads through here, and a
        pending, unknown or cancelled row, or a failure an outside cause
        stopped, is not a verdict on settings.  ``include_stops`` keeps every
        success, failed and partial ending whatever its cause, for a reader
        that applies the rule per subject itself (the print history an
        install sends with a call).  An explicit
        ``outcome=`` filter or ``include_all=True`` sees everything.

        A bad print the repair record sets aside (:meth:`excused_by_repair`)
        is not a judged ending about the print and is left out by default;
        ``count_repair_excused`` keeps it, for a reader of the printer's own
        record.  A job known only from the printer's own log
        (:data:`kiln.failure_vocabulary.PRINTER_LOG`) is never a judged
        ending, so the default leaves it out.  ``include_stops``,
        ``include_all`` and an ``outcome=`` filter keep it, for the person's
        own list; ``witnessed_only`` leaves it out of those too.
        """
        clauses: list[str] = []
        params: list[Any] = []
        if printer_name:
            clauses.append("printer_name = ?")
            params.append(printer_name)
        if file_hash:
            clauses.append("file_hash = ?")
            params.append(file_hash)
        if version_ids is not None:
            ids = [v for v in version_ids if isinstance(v, str) and v]
            if not ids:
                return []
            clauses.append(f"version_id IN ({','.join('?' for _ in ids)})")
            params.extend(ids)
        if design_id:
            clauses.append("design_id = ?")
            params.append(design_id)
        if outcome:
            clauses.append("outcome = ?")
            params.append(outcome)
        elif include_stops:
            clauses.append(f"outcome IN ('success', {_sql_words(FAILED_OUTCOMES)})")
        elif not include_all:
            clauses.append(self._DECIDED if count_repair_excused else self.decided_sql())
        if witnessed_only:
            clauses.append(f"COALESCE(determined_by, '') <> '{PRINTER_LOG}'")
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(limit)
        rows = self._conn.execute(
            f"SELECT * FROM print_outcomes{where} ORDER BY created_at DESC LIMIT ?",
            params,
        ).fetchall()
        return [self._outcome_row_to_dict(r) for r in rows]

    # Aggregate denominators count only judged endings.  A pending or
    # unknown row is a print whose result NOBODY knows — counting it as a
    # non-success would manufacture failures; counting it as success would
    # be the false-success bias this vocabulary exists to prevent.  A
    # cancelled print carries no verdict on the settings either way.
    # ``_DECIDED`` judges the print (design, version, material, settings):
    # a printer stopping itself is not a verdict on any of them.
    # ``_MACHINE_DECIDED`` judges the printer, which a machine stop is.
    # Neither counts a power cut or a run-out spool (kiln.failure_vocabulary).
    # A reader judging the print asks ``decided_sql()``, which also leaves
    # out a bad print the repair record sets aside; ``_DECIDED`` alone is the
    # rule before the repair record.
    _DECIDED = judged_ending_sql()
    _MACHINE_DECIDED = judged_ending_sql(about=ABOUT_THE_MACHINE)

    def printer_log_summary(self, printer_name: str) -> dict[str, int]:
        """The jobs on *printer_name* known only from the printer's own log
        (:data:`kiln.failure_vocabulary.PRINTER_LOG`), counted by how the
        log says each ended: ``jobs``, ``ran_to_end``, ``stopped``,
        ``cancelled`` and ``not_known``.  Kiln saw none of these parts, so
        none of them is in any rate; this is where they are counted."""
        rows = self._conn.execute(
            "SELECT outcome, COUNT(*) FROM print_outcomes "
            f"WHERE printer_name = ? AND determined_by = '{PRINTER_LOG}' GROUP BY outcome",
            (printer_name,),
        ).fetchall()
        by_word = {row[0]: int(row[1]) for row in rows}
        jobs = sum(by_word.values())
        ran = by_word.get("success", 0)
        stopped = sum(by_word.get(word, 0) for word in FAILED_OUTCOMES)
        cancelled = by_word.get("cancelled", 0)
        return {
            "jobs": jobs,
            "ran_to_end": ran,
            "stopped": stopped,
            "cancelled": cancelled,
            "not_known": jobs - ran - stopped - cancelled,
        }

    def get_printer_learning_insights(self, printer_name: str) -> dict[str, Any]:
        """Return aggregated outcome insights for a single printer.

        Every rate counts only endings something of Kiln's or the person
        saw.  Jobs known only from the printer's own log are counted apart,
        under ``printer_own_history`` (:meth:`printer_log_summary`), present
        when there are any."""
        own_log = self.printer_log_summary(printer_name)
        apart = {"printer_own_history": own_log} if own_log["jobs"] else {}
        total = self._conn.execute(
            f"SELECT COUNT(*) FROM print_outcomes WHERE printer_name = ? AND {self._MACHINE_DECIDED}",
            (printer_name,),
        ).fetchone()[0]
        if total == 0:
            return {
                "printer_name": printer_name,
                "total_outcomes": 0,
                "success_rate": 0.0,
                "failure_breakdown": {},
                "stopped_early": {},
                "material_stats": {},
                **apart,
            }
        successes = self._conn.execute(
            "SELECT COUNT(*) FROM print_outcomes "
            f"WHERE printer_name = ? AND outcome = 'success' AND {self._MACHINE_DECIDED}",
            (printer_name,),
        ).fetchone()[0]
        # Failure breakdown: what went wrong on this printer, its own stops
        # included.  A power cut or a run-out spool is counted apart.
        failure_rows = self._conn.execute(
            "SELECT failure_mode, COUNT(*) FROM print_outcomes "
            f"WHERE printer_name = ? AND outcome = 'failed' AND failure_mode IS NOT NULL AND {self._MACHINE_DECIDED} "
            "GROUP BY failure_mode ORDER BY COUNT(*) DESC",
            (printer_name,),
        ).fetchall()
        failure_breakdown = {row[0]: row[1] for row in failure_rows}
        stopped_rows = self._conn.execute(
            "SELECT failure_mode, COUNT(*) FROM print_outcomes "
            f"WHERE printer_name = ? AND outcome IN ({_sql_words(FAILED_OUTCOMES)}) "
            f"AND failure_mode IN ({_sql_words(OUTSIDE_CAUSES)}) "
            "GROUP BY failure_mode ORDER BY COUNT(*) DESC",
            (printer_name,),
        ).fetchall()
        stopped_early = {row[0]: row[1] for row in stopped_rows}
        # Material stats
        material_rows = self._conn.execute(
            "SELECT material_type, "
            "  COUNT(*) as total, "
            "  SUM(CASE WHEN outcome = 'success' THEN 1 ELSE 0 END) as wins "
            "FROM print_outcomes "
            f"WHERE printer_name = ? AND material_type IS NOT NULL AND {self.decided_sql()} "
            "GROUP BY material_type ORDER BY total DESC",
            (printer_name,),
        ).fetchall()
        material_stats = {}
        for row in material_rows:
            material_stats[row[0]] = {
                "count": row[1],
                "success_rate": round(row[2] / row[1], 2) if row[1] else 0.0,
            }
        return {
            "printer_name": printer_name,
            "total_outcomes": total,
            "success_rate": round(successes / total, 2) if total else 0.0,
            "failure_breakdown": failure_breakdown,
            "stopped_early": stopped_early,
            "material_stats": material_stats,
            **apart,
        }

    #: A print whose ending is SETTLED: it ended one of the three ways a print
    #: can end and something said so (``determined_by``).  Routing by a
    #: version's results reads only these rows: a pending, unknown or
    #: cancelled print says nothing about how a machine prints that version,
    #: and neither does a decided word nobody stands behind.
    _SETTLED = f"{_DECIDED} AND determined_by IS NOT NULL"

    def settled_version_results(
        self, version_id: str, machine_fingerprint: str | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Each machine's SETTLED results printing *version_id*, off this
        computer's own print rows, with their age and the machine's recent form.

        One entry per machine that has a settled print of this version
        (:attr:`_SETTLED`; ``success`` here is ``completed`` in the account's
        words), keyed by fingerprint::

            {"completed": n, "failed": n, "partial": n,       # the counts
             "faded": {"completed": x, "failed": x, "partial": x},
             "machine_recent": {"completed": n, "failed": n, "partial": n}}

        ``faded`` is the same evidence weighted toward the machine's current
        condition; ``machine_recent`` is that machine's recent settled prints
        of any version.  The counts stay whole.

        *machine_fingerprint* keeps one machine.  A row with no fingerprint
        belongs to no machine and is left out.  Empty when the version was
        never printed here.  This is the one reader behind every door that
        routes a print by the version's results: the candidate builder
        (:func:`kiln.routing_candidates.collect_routing_candidates`) keys each
        machine's entry back to its registry name; the fingerprint stays here.
        """
        if not isinstance(version_id, str) or not version_id.strip():
            return {}
        clauses = ["p.version_id = ?", "p.machine_fingerprint IS NOT NULL",
                   f"{judged_ending_sql('p')} AND p.determined_by IS NOT NULL"]
        params: list[Any] = [version_id.strip()]
        if machine_fingerprint:
            clauses.append("p.machine_fingerprint = ?")
            params.append(machine_fingerprint)
        rows = self._conn.execute(
            "SELECT p.machine_fingerprint, p.outcome, p.created_at, "
            "  (SELECT COUNT(*) FROM print_outcomes q "
            "    WHERE q.machine_fingerprint = p.machine_fingerprint AND q.id > p.id "
            f"      AND {judged_ending_sql('q', about=ABOUT_THE_MACHINE)}) "
            f"FROM print_outcomes p WHERE {' AND '.join(clauses)}",
            params,
        ).fetchall()
        word = {"success": "completed", "failed": "failed", "partial": "partial"}
        out: dict[str, dict[str, Any]] = {}
        repaired_at: dict[str, float | None] = {}
        for fingerprint, outcome, started_at, later in rows:
            key = word.get(str(outcome))
            if key is None:
                continue
            fingerprint = str(fingerprint)
            entry = out.setdefault(fingerprint, {
                "completed": 0, "failed": 0, "partial": 0,
                "faded": {"completed": 0.0, "failed": 0.0, "partial": 0.0},
            })
            entry[key] += 1
            if fingerprint not in repaired_at:
                repaired_at[fingerprint] = self._latest_repair_time(fingerprint)
            if not self._before_repair(started_at, repaired_at[fingerprint]):
                entry["faded"][key] += 0.5 ** (int(later or 0) / FADE_HALF_LIFE_PRINTS)
        for fingerprint, entry in out.items():
            entry["faded"] = {k: round(v, 4) for k, v in entry["faded"].items()}
            entry["machine_recent"] = self._machine_recent_results(fingerprint, since=repaired_at.get(fingerprint))
        return out

    def _machine_recent_results(self, machine_fingerprint: str, since: float | None = None) -> dict[str, int]:
        """The machine's last :data:`RECENT_PRINTS` settled prints of any
        version, counted by ending; only prints started at or after *since*
        (the machine's latest repair) when one is given."""
        clauses = ["machine_fingerprint = ?", f"{self._MACHINE_DECIDED} AND determined_by IS NOT NULL"]
        params: list[Any] = [machine_fingerprint]
        if since is not None:
            clauses.append("created_at >= ?")
            params.append(float(since))
        params.append(RECENT_PRINTS)
        rows = self._conn.execute(
            f"SELECT outcome FROM print_outcomes WHERE {' AND '.join(clauses)} ORDER BY id DESC LIMIT ?",
            params,
        ).fetchall()
        recent = {"completed": 0, "failed": 0, "partial": 0}
        for (outcome,) in rows:
            key = {"success": "completed", "failed": "failed", "partial": "partial"}.get(str(outcome))
            if key:
                recent[key] += 1
        return recent

    @staticmethod
    def _before_repair(started_at: Any, repaired_at: float | None) -> bool:
        """A print that started before the machine's latest repair ran on the
        machine as it was; one with no start time on record is read as
        after, so a blank never wipes a result."""
        if repaired_at is None or started_at is None:
            return False
        try:
            return float(started_at) < float(repaired_at)
        except (TypeError, ValueError):
            return False

    # ------------------------------------------------------------------
    # Printer repairs: what a person said about a machine's condition
    # ------------------------------------------------------------------

    def add_machine_repair(
        self, machine_fingerprint: str, printer_name: str, status: str,
        *, kind: str | None = None, note: str | None = None, marked_at: float | None = None,
        origin: str = "here", account_source_id: str | None = None,
        written_at: float | None = None,
    ) -> int:
        """Append one mark to a machine's repair record and return its row id.
        The engine (:mod:`kiln.machine_repairs`) decides what a mark may say;
        this only writes it.  A mark is never edited or deleted: a
        retraction is itself a row (``status = 'clear'``), and the only
        update a row takes is bookkeeping (its account id, whether the
        account took it, and a copy the account took back).  *origin* is
        ``here`` for a mark made on this computer (its account id is minted
        when it goes up) and ``account`` for one brought down from the
        person's account, which carries the id it already has there.
        *written_at* is when the mark was written, when the caller knows
        better than this computer's clock."""
        now = time.time() if written_at is None else float(written_at)
        with self._write_lock:
            cur = self._conn.execute(
                "INSERT INTO machine_repairs "
                "(machine_fingerprint, printer_name, status, kind, note, marked_at, created_at, "
                "determined_by, origin, account_source_id, account_pushed) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'user_reported', ?, ?, ?)",
                (machine_fingerprint, printer_name, status, kind, note,
                 float(now if marked_at is None else marked_at), now,
                 origin, account_source_id, 1 if origin == "account" else 0),
            )
            self._conn.commit()
        self._repair_record_changed(machine_fingerprint)
        return int(cur.lastrowid)

    def machine_repair_marks(self, machine_fingerprint: str) -> list[dict[str, Any]]:
        """Every mark on a machine's repair record, as written, in the order
        of the moments they are FOR (``marked_at``, then the row): a mark
        brought down from the account was made elsewhere, so the order it
        arrived in here says nothing."""
        rows = self._conn.execute(
            "SELECT id, printer_name, status, kind, note, marked_at, created_at, determined_by, "
            "origin, account_source_id "
            "FROM machine_repairs WHERE machine_fingerprint = ? "
            "AND COALESCE(origin, 'here') != 'withdrawn' ORDER BY marked_at ASC, id ASC",
            (machine_fingerprint,),
        ).fetchall()
        return [
            {"id": int(r[0]), "printer_name": r[1], "status": r[2], "kind": r[3], "note": r[4],
             "marked_at": float(r[5]), "created_at": float(r[6]), "determined_by": r[7],
             "origin": r[8] or "here", "account_source_id": r[9]}
            for r in rows
        ]

    @staticmethod
    def standing_repair_marks(marks: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """The marks of a record still standing, from *marks* in the order
        :meth:`machine_repair_marks` gives them.  A ``clear`` retracts the
        latest standing mark that was WRITTEN before it (``created_at``):
        a repair dated back to last week, recorded after a clear, is not
        what that clear took back.  One rule for this computer's record and
        for the account's (``kiln_pro.cloud.machine_repairs``)."""
        standing: list[dict[str, Any]] = []
        for mark in marks:
            if mark["status"] != "clear":
                standing.append(mark)
                continue
            written = mark.get("created_at") or 0.0
            for i in range(len(standing) - 1, -1, -1):
                if (standing[i].get("created_at") or 0.0) <= written:
                    del standing[i]
                    break
        return standing

    def machine_condition(self, machine_fingerprint: str) -> dict[str, Any]:
        """A machine's condition from its repair record.

        Marks are read in the order of their moments; a ``clear`` retracts
        the latest mark still standing that was written before it
        (:meth:`standing_repair_marks`).  The condition is the latest
        standing mark: none -> ``ok``; ``needed`` -> ``needs_repair``
        (``since``); ``done`` -> ``repaired`` (``repaired_at``, ``kind``).
        ``repaired_at`` is the latest standing ``done`` whatever came after
        it, because that is the line the version readers draw: a machine
        marked needs repair again keeps the reset its last repair earned.
        Times are epoch seconds; ``marks`` is the whole record, retractions
        included.
        """
        marks = self.machine_repair_marks(machine_fingerprint)
        standing = self.standing_repair_marks(marks)
        dones = [m for m in standing if m["status"] == "done"]
        latest_done = max(dones, key=lambda m: m["marked_at"]) if dones else None
        current = standing[-1] if standing else None
        out: dict[str, Any] = {
            "state": "ok",
            "since": None,
            "repaired_at": latest_done["marked_at"] if latest_done else None,
            "kind": latest_done["kind"] if latest_done else None,
            "marks": marks,
        }
        if current is not None and current["status"] == "needed":
            out["state"] = "needs_repair"
            out["since"] = current["marked_at"]
            out["kind"] = current["kind"]
        elif current is not None:
            out["state"] = "repaired"
        return out

    @staticmethod
    def needs_repair_windows(standing: list[dict[str, Any]]) -> list[tuple[float, float | None]]:
        """The times a machine stood marked as needing repair, from its
        standing marks (:meth:`standing_repair_marks`) in the order of their
        moments: each ``(from, until)``, opened by a ``needed`` and closed by
        the next ``done``; ``until`` is ``None`` for a mark still standing.
        A ``done`` with no ``needed`` before it opens and closes nothing."""
        windows: list[tuple[float, float | None]] = []
        since: float | None = None
        for mark in standing:
            if mark["status"] == "needed":
                if since is None:
                    since = float(mark["marked_at"])
            elif mark["status"] == "done" and since is not None:
                windows.append((since, float(mark["marked_at"])))
                since = None
        if since is not None:
            windows.append((since, None))
        return windows

    def repair_windows(self) -> dict[str, list[tuple[float, float | None]]]:
        """Every machine's needs-repair windows (:meth:`needs_repair_windows`),
        by fingerprint: what :func:`kiln.failure_vocabulary.excused_by_repair`
        and its SQL form read.  Machines with no window are left out, and so
        is one whose fingerprint cannot be named in a SQL condition.  A record
        that cannot be read gives no windows, so nothing is set aside."""
        from kiln.failure_vocabulary import plain_fingerprint

        try:
            rows = self._conn.execute(
                "SELECT DISTINCT machine_fingerprint FROM machine_repairs WHERE status = 'needed'"
            ).fetchall()
            out: dict[str, list[tuple[float, float | None]]] = {}
            for (fingerprint,) in rows:
                if not plain_fingerprint(fingerprint):
                    logger.debug("repair windows not read for a machine whose fingerprint is not plain")
                    continue
                windows = self.needs_repair_windows(
                    self.standing_repair_marks(self.machine_repair_marks(fingerprint))
                )
                if windows:
                    out[fingerprint] = windows
            return out
        except Exception:  # noqa: BLE001 -- a record that cannot be read sets nothing aside
            logger.debug("repair windows not read", exc_info=True)
            return {}

    # ------------------------------------------------------------------
    # Printer check-ins: one question about a printer, and its answer
    # (kiln._pro_printer_checkin_bridge)
    # ------------------------------------------------------------------

    _CHECKIN_COLUMNS = (
        "id, machine_fingerprint, printer_name, episode, about, question, asked_job_id, "
        "shown_job_id, shown_at, received_at, answer, answered_at"
    )

    @staticmethod
    def _checkin_row(raw: Any) -> dict[str, Any]:
        keys = ("id", "machine_fingerprint", "printer_name", "episode", "about", "question",
                "asked_job_id", "shown_job_id", "shown_at", "received_at", "answer", "answered_at")
        return dict(zip(keys, tuple(raw), strict=True))

    def machine_print_rows(self, machine_fingerprint: str, limit: int = 400) -> list[dict[str, Any]]:
        """The newest *limit* print rows of one machine, newest first,
        whatever their ending."""
        rows = self._conn.execute(
            "SELECT * FROM print_outcomes WHERE machine_fingerprint = ? ORDER BY created_at DESC LIMIT ?",
            (machine_fingerprint, int(limit)),
        ).fetchall()
        return [self._outcome_row_to_dict(r) for r in rows]

    def set_printer_checkin(
        self, machine_fingerprint: str, printer_name: str, question: dict[str, Any] | None,
        *, asked_job_id: str,
    ) -> None:
        """Keep the one question waiting for a machine, as Kiln's servers
        answered at the ending *asked_job_id*; ``None`` leaves none waiting.

        Every unanswered question of the machine stops waiting.  *question*
        (its ``episode`` is the key) then waits at *asked_job_id*; a question
        already shown at that same ending keeps that it was shown.  An
        answered episode is never made to wait again."""
        now = time.time()
        with self._write_lock:
            self._conn.execute(
                "UPDATE printer_checkins SET asked_job_id = NULL "
                "WHERE machine_fingerprint = ? AND answer IS NULL AND (episode != ? OR asked_job_id != ?)",
                (machine_fingerprint, (question or {}).get("episode") or "", asked_job_id),
            )
            if question:
                episode = str(question["episode"])
                held = self._conn.execute(
                    "SELECT id, answer, asked_job_id FROM printer_checkins "
                    "WHERE machine_fingerprint = ? AND episode = ?",
                    (machine_fingerprint, episode),
                ).fetchone()
                text = json.dumps(question)
                if held is None:
                    self._conn.execute(
                        "INSERT INTO printer_checkins (machine_fingerprint, printer_name, episode, about, "
                        "question, asked_job_id, received_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (machine_fingerprint, printer_name, episode, question.get("about"), text,
                         asked_job_id, now),
                    )
                elif held[1] is None:
                    self._conn.execute(
                        "UPDATE printer_checkins SET printer_name = ?, about = ?, question = ?, "
                        "asked_job_id = ?, received_at = ? WHERE id = ?",
                        (printer_name, question.get("about"), text, asked_job_id, now, held[0]),
                    )
            self._conn.commit()

    def printer_checkin_waiting(self, machine_fingerprint: str) -> dict[str, Any] | None:
        """The question waiting for a machine, or ``None``."""
        raw = self._conn.execute(
            f"SELECT {self._CHECKIN_COLUMNS} FROM printer_checkins WHERE machine_fingerprint = ? "
            "AND answer IS NULL AND asked_job_id IS NOT NULL ORDER BY received_at DESC, id DESC LIMIT 1",
            (machine_fingerprint,),
        ).fetchone()
        return self._checkin_row(raw) if raw is not None else None

    def get_printer_checkin(self, episode: str) -> dict[str, Any] | None:
        """The newest question kept under *episode*, or ``None``."""
        raw = self._conn.execute(
            f"SELECT {self._CHECKIN_COLUMNS} FROM printer_checkins WHERE episode = ? "
            "ORDER BY received_at DESC, id DESC LIMIT 1",
            (episode,),
        ).fetchone()
        return self._checkin_row(raw) if raw is not None else None

    def mark_printer_checkin_shown(self, row_id: int, job_id: str) -> None:
        """Record that a question was shown to the person at the ending *job_id*."""
        with self._write_lock:
            self._conn.execute(
                "UPDATE printer_checkins SET shown_job_id = ?, shown_at = ? WHERE id = ?",
                (job_id, time.time(), int(row_id)),
            )
            self._conn.commit()

    def answer_printer_checkin(self, row_id: int, answer: str, *, answered_at: float | None = None) -> None:
        """Record the person's answer to a question; it stops waiting.  The
        first answer stands."""
        with self._write_lock:
            self._conn.execute(
                "UPDATE printer_checkins SET answer = ?, answered_at = ?, asked_job_id = NULL "
                "WHERE id = ? AND answer IS NULL",
                (answer, float(time.time() if answered_at is None else answered_at), int(row_id)),
            )
            self._conn.commit()

    def printer_checkins_answered(self, machine_fingerprint: str, limit: int = 200) -> list[dict[str, Any]]:
        """Every answered question of a machine, newest first: ``episode``,
        ``about``, ``answer``, ``answered_at``."""
        rows = self._conn.execute(
            "SELECT episode, about, answer, answered_at FROM printer_checkins "
            "WHERE machine_fingerprint = ? AND answer IS NOT NULL ORDER BY answered_at DESC, id DESC LIMIT ?",
            (machine_fingerprint, int(limit)),
        ).fetchall()
        return [
            {"episode": r[0], "about": r[1], "answer": r[2], "answered_at": float(r[3]) if r[3] is not None else None}
            for r in rows
        ]

    def decided_sql(self, alias: str = "") -> str:
        """The endings that count about the print, as a SQL condition over
        ``print_outcomes``: :attr:`_DECIDED` less the bad prints this
        computer's repair record sets aside (:meth:`repair_windows`).  Takes
        no parameters.  Every reader that judges a design, a version, a
        material or settings asks here."""
        return judged_ending_sql(alias, repair_windows=self.repair_windows())

    def excused_by_repair(self, row: dict[str, Any] | None) -> bool:
        """Whether *row* (a ``print_outcomes`` row) is a bad print the repair
        record sets aside (:func:`kiln.failure_vocabulary.excused_by_repair`)."""
        from kiln.failure_vocabulary import excused_by_repair

        if not isinstance(row, dict) or not row.get("machine_fingerprint"):
            return False
        return excused_by_repair(
            row.get("outcome"), row.get("failure_mode"), row.get("determined_by"),
            machine_fingerprint=row.get("machine_fingerprint"), started_at=row.get("created_at"),
            repair_windows=self.repair_windows(),
        )

    #: How many of the newest print rows an ending is looked for among.
    _ENDING_ROW_SEARCH = 50

    def print_row_for_ending(
        self, job_id: str | None, file_name: str | None = None, *, printer_name: str | None = None,
    ) -> dict[str, Any] | None:
        """The newest print row, by start time, that an ending under
        *job_id* (a job label) or *file_name* belongs to: its job id is that
        label, or its file is that file with or without its folder and
        extensions.  Looked for among the :attr:`_ENDING_ROW_SEARCH` newest
        rows, of *printer_name* alone when it is named; ``None`` when none of
        them is it."""
        keys = {k for k in (job_id, file_name) if isinstance(k, str) and k}
        stems = {_file_stem_token(k) for k in keys} - {""}
        if not keys:
            return None
        on = "WHERE printer_name = ? " if printer_name else ""
        rows = self._conn.execute(
            f"SELECT * FROM print_outcomes {on}ORDER BY created_at DESC LIMIT ?",
            (*([printer_name] if printer_name else []), self._ENDING_ROW_SEARCH),
        ).fetchall()
        for raw in rows:
            row = self._outcome_row_to_dict(raw)
            if row.get("job_id") in keys or stems & {
                _file_stem_token(row.get("job_id")), _file_stem_token(row.get("file_name")),
            }:
                return row
        return None

    def print_outcome_row(self, row_id: int) -> dict[str, Any] | None:
        """The print row with id *row_id*, or ``None``."""
        raw = self._conn.execute("SELECT * FROM print_outcomes WHERE id = ?", (row_id,)).fetchone()
        return self._outcome_row_to_dict(raw) if raw is not None else None

    # The account's copy of a repair mark (kiln.machine_repair_courier)

    def repairs_owed_to_account(self, limit: int = 200) -> list[dict[str, Any]]:
        """Marks made on this computer the account has not taken yet, oldest
        first, each with its ``machine_fingerprint``."""
        rows = self._conn.execute(
            "SELECT id, machine_fingerprint, printer_name, status, kind, marked_at, created_at, "
            "account_source_id FROM machine_repairs "
            "WHERE COALESCE(origin, 'here') = 'here' AND COALESCE(account_pushed, 0) = 0 "
            "ORDER BY id ASC LIMIT ?",
            (limit,),
        ).fetchall()
        return [
            {"id": int(r[0]), "machine_fingerprint": r[1], "printer_name": r[2], "status": r[3],
             "kind": r[4], "marked_at": float(r[5]), "created_at": float(r[6]), "account_source_id": r[7]}
            for r in rows
        ]

    def claim_repair_sync_id(self, row_id: int) -> str:
        """The mark's id on the account: minted once, never changed after."""
        import uuid

        with self._write_lock:
            row = self._conn.execute(
                "SELECT account_source_id FROM machine_repairs WHERE id = ?", (row_id,)
            ).fetchone()
            if row is not None and row[0]:
                return str(row[0])
            sync_id = uuid.uuid4().hex
            self._conn.execute(
                "UPDATE machine_repairs SET account_source_id = ? "
                "WHERE id = ? AND account_source_id IS NULL",
                (sync_id, row_id),
            )
            self._conn.commit()
            got = self._conn.execute(
                "SELECT account_source_id FROM machine_repairs WHERE id = ?", (row_id,)
            ).fetchone()
            return str(got[0]) if got and got[0] else sync_id

    def mark_repair_pushed(self, row_id: int) -> None:
        """Record that the account took the mark *row_id*."""
        with self._write_lock:
            self._conn.execute(
                "UPDATE machine_repairs SET account_pushed = 1 WHERE id = ?", (row_id,)
            )
            self._conn.commit()

    def absorb_account_repair(
        self, machine_fingerprint: str, printer_name: str, *, account_source_id: str,
        status: str, kind: str | None, marked_at: float, created_at: float | None = None,
    ) -> bool:
        """Keep a mark from the person's account on this computer's record
        of the machine, unless a row with that account id is already here
        (this computer's own mark gone up and come back, or one absorbed
        before).  A copy the account had taken back
        (:meth:`withdraw_account_repairs`) that the account sends again
        stands again, as the same row.  ``True`` when a mark was written or
        stood again."""
        with self._write_lock:
            seen = self._conn.execute(
                "SELECT id, origin FROM machine_repairs WHERE account_source_id = ? LIMIT 1",
                (account_source_id,),
            ).fetchone()
            if seen is not None and seen[1] != "withdrawn":
                return False
            if seen is not None:
                self._conn.execute(
                    "UPDATE machine_repairs SET origin = 'account', machine_fingerprint = ? WHERE id = ?",
                    (machine_fingerprint, int(seen[0])),
                )
            else:
                now = time.time()
                self._conn.execute(
                    "INSERT INTO machine_repairs "
                    "(machine_fingerprint, printer_name, status, kind, note, marked_at, created_at, "
                    "determined_by, origin, account_source_id, account_pushed) "
                    "VALUES (?, ?, ?, ?, NULL, ?, ?, 'user_reported', 'account', ?, 1)",
                    (machine_fingerprint, printer_name, status, kind, float(marked_at),
                     float(created_at if created_at is not None else now), account_source_id),
                )
            self._conn.commit()
        self._repair_record_changed(machine_fingerprint)
        return True

    def withdraw_account_repairs(self, machine_fingerprint: str, standing_source_ids: set[str]) -> int:
        """Take back the copies of account marks this machine holds that the
        account no longer says are this machine's: the account's answer for
        the machine names every mark on it (*standing_source_ids*), so a copy
        it leaves out belongs to another printer -- the link that brought it
        down was undone (``set_machine_repair(different_from=...)``).  Only
        copies (``origin = 'account'``) are taken back, never a mark made on
        this computer; the row is kept, set aside as ``withdrawn``, and stands
        again if the account sends it again.  Returns how many were taken
        back."""
        rows = self._conn.execute(
            "SELECT id, account_source_id FROM machine_repairs "
            "WHERE machine_fingerprint = ? AND origin = 'account'",
            (machine_fingerprint,),
        ).fetchall()
        gone = [int(r[0]) for r in rows if str(r[1] or "") not in standing_source_ids]
        if not gone:
            return 0
        with self._write_lock:
            self._conn.executemany(
                "UPDATE machine_repairs SET origin = 'withdrawn' WHERE id = ? AND origin = 'account'",
                [(row_id,) for row_id in gone],
            )
            self._conn.commit()
        self._repair_record_changed(machine_fingerprint)
        return len(gone)

    def _latest_repair_time(self, machine_fingerprint: str) -> float | None:
        try:
            return self.machine_condition(machine_fingerprint)["repaired_at"]
        except Exception:  # noqa: BLE001 -- a record that cannot be read resets nothing
            logger.debug("repair record for a machine not read", exc_info=True)
            return None

    def prints_before_repair(self, machine_fingerprint: str, repaired_at: float) -> dict[str, int]:
        """How much of a machine's settled record a repair at *repaired_at*
        sets aside: ``{"prints_before": n, "versions_affected": n}`` --
        settled prints of any version that started before it, and how many
        kept versions those prints were of."""
        row = self._conn.execute(
            "SELECT COUNT(*), COUNT(DISTINCT version_id) FROM print_outcomes "
            f"WHERE machine_fingerprint = ? AND created_at < ? AND {self._SETTLED}",
            (machine_fingerprint, float(repaired_at)),
        ).fetchone()
        return {"prints_before": int(row[0] or 0), "versions_affected": int(row[1] or 0)}

    def get_file_outcomes(self, file_hash: str) -> dict[str, Any]:
        """Return outcome data for a specific file across all printers."""
        rows = self._conn.execute(
            "SELECT printer_name, "
            "  COUNT(*) as total, "
            "  SUM(CASE WHEN outcome = 'success' THEN 1 ELSE 0 END) as wins "
            "FROM print_outcomes "
            f"WHERE file_hash = ? AND {self._MACHINE_DECIDED} "
            "GROUP BY printer_name ORDER BY (CAST(wins AS REAL) / total) DESC, total DESC",
            (file_hash,),
        ).fetchall()
        outcomes_by_printer = {}
        for row in rows:
            outcomes_by_printer[row[0]] = {
                "total": row[1],
                "successes": row[2],
                "success_rate": round(row[2] / row[1], 2) if row[1] else 0.0,
            }
        printers_tried = list(outcomes_by_printer.keys())
        best = printers_tried[0] if printers_tried else None
        return {
            "file_hash": file_hash,
            "printers_tried": printers_tried,
            "best_printer": best,
            "outcomes_by_printer": outcomes_by_printer,
        }

    def suggest_printer_for_outcome(
        self,
        file_hash: str | None = None,
        material_type: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return printers ranked by success rate for the given criteria."""
        clauses: list[str] = [self._MACHINE_DECIDED]
        params: list[Any] = []
        if file_hash:
            clauses.append("file_hash = ?")
            params.append(file_hash)
        if material_type:
            clauses.append("material_type = ?")
            params.append(material_type)
        where = " WHERE " + " AND ".join(clauses)
        rows = self._conn.execute(
            f"SELECT printer_name, "
            f"  COUNT(*) as total, "
            f"  SUM(CASE WHEN outcome = 'success' THEN 1 ELSE 0 END) as wins "
            f"FROM print_outcomes{where} "
            f"GROUP BY printer_name "
            f"ORDER BY (CAST(wins AS REAL) / total) DESC, total DESC",
            params,
        ).fetchall()
        results = []
        for row in rows:
            results.append(
                {
                    "printer_name": row[0],
                    "total_prints": row[1],
                    "successes": row[2],
                    "success_rate": round(row[2] / row[1], 2) if row[1] else 0.0,
                }
            )
        return results

    def get_successful_settings(
        self,
        printer_name: str | None = None,
        material_type: str | None = None,
        file_hash: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Return settings from successful print outcomes.

        Filters by printer, material, and/or file hash. Returns only
        outcomes where outcome='success' and settings is not NULL,
        ordered by quality_grade (excellent > good > acceptable > poor)
        then by created_at descending.
        """
        clauses: list[str] = ["outcome = 'success'", "settings IS NOT NULL"]
        params: list[Any] = []
        if printer_name:
            clauses.append("printer_name = ?")
            params.append(printer_name)
        if material_type:
            clauses.append("material_type = ?")
            params.append(material_type)
        if file_hash:
            clauses.append("file_hash = ?")
            params.append(file_hash)
        where = " WHERE " + " AND ".join(clauses)
        params.append(limit)
        rows = self._conn.execute(
            f"SELECT * FROM print_outcomes{where} "
            "ORDER BY "
            "CASE quality_grade "
            "  WHEN 'excellent' THEN 0 "
            "  WHEN 'good' THEN 1 "
            "  WHEN 'acceptable' THEN 2 "
            "  WHEN 'poor' THEN 3 "
            "  ELSE 4 "
            "END, created_at DESC LIMIT ?",
            params,
        ).fetchall()
        return [self._outcome_row_to_dict(r) for r in rows]

    def _outcome_row_to_dict(self, row) -> dict[str, Any]:
        """Convert a print_outcomes row to a dictionary.  Whose the print is
        and where it was sent (:mod:`kiln.print_accounts`) are read by this
        store alone, so no reader is handed them."""
        d = dict(row)
        d.pop("account_at_start", None)
        d.pop("account_sent_to", None)
        if d.get("settings"):
            d["settings"] = json.loads(d["settings"])
        if d.get("environment"):
            d["environment"] = json.loads(d["environment"])
        d.pop("spools_said", None)
        for name in ("material_grams_by_extruder", "printed_with"):
            if isinstance(d.get(name), str):
                try:
                    d[name] = json.loads(d[name])
                except ValueError:
                    d[name] = None
        return d

    # ------------------------------------------------------------------
    # Model Cache
    # ------------------------------------------------------------------

    def save_cache_entry(self, entry) -> None:
        """Insert a model cache entry.

        Args:
            entry: A :class:`ModelCacheEntry` dataclass instance.
        """
        import json as _json

        with self._write_lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO model_cache
                    (cache_id, file_name, file_path, file_hash,
                     file_size_bytes, source, source_id, prompt,
                     tags, dimensions, print_count, last_printed_at,
                     created_at, metadata)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry.cache_id,
                    entry.file_name,
                    entry.file_path,
                    entry.file_hash,
                    entry.file_size_bytes,
                    entry.source,
                    entry.source_id,
                    entry.prompt,
                    _json.dumps(entry.tags) if entry.tags else "[]",
                    _json.dumps(entry.dimensions) if entry.dimensions else None,
                    entry.print_count,
                    entry.last_printed_at,
                    entry.created_at,
                    _json.dumps(entry.metadata) if entry.metadata else "{}",
                ),
            )
            self._conn.commit()

    def _cache_row_to_entry(self, row):
        """Convert a model_cache row to a ModelCacheEntry."""
        from kiln.model_cache import ModelCacheEntry

        d = dict(row)
        tags = json.loads(d["tags"]) if d.get("tags") else []
        dimensions = json.loads(d["dimensions"]) if d.get("dimensions") else None
        metadata = json.loads(d["metadata"]) if d.get("metadata") else {}
        return ModelCacheEntry(
            cache_id=d["cache_id"],
            file_name=d["file_name"],
            file_path=d["file_path"],
            file_hash=d["file_hash"],
            file_size_bytes=d["file_size_bytes"],
            source=d["source"],
            source_id=d.get("source_id"),
            prompt=d.get("prompt"),
            tags=tags,
            dimensions=dimensions,
            print_count=d.get("print_count", 0),
            last_printed_at=d.get("last_printed_at"),
            created_at=d["created_at"],
            metadata=metadata,
        )

    def get_cache_entry(self, cache_id: str):
        """Return a ModelCacheEntry by cache_id, or ``None``."""
        row = self._conn.execute("SELECT * FROM model_cache WHERE cache_id = ?", (cache_id,)).fetchone()
        if row is None:
            return None
        return self._cache_row_to_entry(row)

    def get_cache_entry_by_hash(self, file_hash: str):
        """Return a ModelCacheEntry by file_hash, or ``None``."""
        row = self._conn.execute(
            "SELECT * FROM model_cache WHERE file_hash = ? LIMIT 1",
            (file_hash,),
        ).fetchone()
        if row is None:
            return None
        return self._cache_row_to_entry(row)

    def search_cache(
        self,
        *,
        query: str | None = None,
        source: str | None = None,
        tags: list[str] | None = None,
        limit: int = 20,
    ):
        """Search cached models by name, source, tags, or prompt text."""
        clauses: list[str] = []
        params: list[Any] = []

        if query:
            like_q = f"%{query}%"
            clauses.append("(file_name LIKE ? OR prompt LIKE ? OR tags LIKE ?)")
            params.extend([like_q, like_q, like_q])

        if source:
            clauses.append("source = ? COLLATE NOCASE")
            params.append(source)

        if tags:
            for tag in tags:
                clauses.append("tags LIKE ?")
                params.append(f"%{tag}%")

        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(limit)
        rows = self._conn.execute(
            f"SELECT * FROM model_cache{where} ORDER BY created_at DESC LIMIT ?",
            params,
        ).fetchall()
        return [self._cache_row_to_entry(r) for r in rows]

    def list_cache_entries(self, *, limit: int = 50, offset: int = 0):
        """List all cached models, newest first."""
        rows = self._conn.execute(
            "SELECT * FROM model_cache ORDER BY created_at DESC LIMIT ? OFFSET ?",
            (limit, offset),
        ).fetchall()
        return [self._cache_row_to_entry(r) for r in rows]

    def record_cache_print(self, cache_id: str) -> None:
        """Increment print_count and update last_printed_at."""
        now = time.time()
        with self._write_lock:
            self._conn.execute(
                "UPDATE model_cache SET print_count = print_count + 1, last_printed_at = ? WHERE cache_id = ?",
                (now, cache_id),
            )
            self._conn.commit()

    def delete_cache_entry(self, cache_id: str) -> bool:
        """Delete a model cache entry by ID. Returns True if a row was deleted."""
        with self._write_lock:
            cur = self._conn.execute("DELETE FROM model_cache WHERE cache_id = ?", (cache_id,))
            self._conn.commit()
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Cleanup & Maintenance
    # ------------------------------------------------------------------

    def cleanup(self, max_age_days: int = 90) -> dict[str, int]:
        """Delete old completed/failed jobs and events, then VACUUM.

        Parameters:
            max_age_days: Records older than this many days are purged.

        Returns:
            A dict with ``"jobs_deleted"``, ``"events_deleted"`` counts.
        """
        cutoff = time.time() - (max_age_days * 86400)
        jobs_deleted = 0
        events_deleted = 0

        with self._write_lock:
            cursor = self._conn.execute(
                "DELETE FROM jobs WHERE status IN ('completed', 'failed', 'cancelled') AND submitted_at < ?",
                (cutoff,),
            )
            jobs_deleted = cursor.rowcount

            cursor = self._conn.execute(
                "DELETE FROM events WHERE timestamp < ?",
                (cutoff,),
            )
            events_deleted = cursor.rowcount

            self._conn.commit()
            self._conn.execute("VACUUM")

        return {"jobs_deleted": jobs_deleted, "events_deleted": events_deleted}

    def db_size_bytes(self) -> int:
        """Return the current size of the database file in bytes."""
        try:
            return os.path.getsize(self._db_path)
        except OSError:
            return 0

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    # Safety audit log
    # ------------------------------------------------------------------

    def _get_hmac_key(self) -> bytes:
        """Return the HMAC key for audit log signing.

        Uses ``KILN_AUDIT_HMAC_KEY`` env var if set, otherwise loads (or
        generates) a random 32-byte key persisted at
        ``~/.kiln/audit_hmac.key`` with ``0o600`` permissions.
        """
        if self._audit_hmac_key_cache is not None:
            return self._audit_hmac_key_cache

        env_key = os.environ.get("KILN_AUDIT_HMAC_KEY", "")
        if env_key:
            self._audit_hmac_key_cache = env_key.encode("utf-8")
            return self._audit_hmac_key_cache

        key_path = os.path.join(str(Path.home()), ".kiln", "audit_hmac.key")
        try:
            if os.path.isfile(key_path):
                with open(key_path, "rb") as fh:
                    key = fh.read()
                if len(key) >= 32:
                    self._audit_hmac_key_cache = key
                    return key

            # Generate a new random HMAC key.
            key = os.urandom(32)
            key_dir = os.path.dirname(key_path)
            os.makedirs(key_dir, mode=0o700, exist_ok=True)
            with open(key_path, "wb") as fh:
                fh.write(key)
            os.chmod(key_path, stat.S_IRUSR | stat.S_IWUSR)  # 0o600
            logger.info("Generated new audit HMAC key at %s", key_path)
            self._audit_hmac_key_cache = key
            return key
        except OSError as exc:
            key = os.urandom(32)
            logger.error(
                "Could not read/write HMAC key file %s (%s); "
                "using an ephemeral in-memory key for this process only. "
                "Set KILN_AUDIT_HMAC_KEY or fix file permissions for durable audit signatures.",
                key_path,
                exc,
            )
            self._audit_hmac_key_cache = key
            return key

    def _compute_audit_hmac(self, row_data: dict[str, Any]) -> str:
        """Compute an HMAC-SHA256 signature for an audit log row.

        :param row_data: Dict with keys: timestamp, tool_name, safety_level,
            action, agent_id, printer_name, details.
        :returns: Hex-encoded HMAC digest.
        """
        key = self._get_hmac_key()
        # Build a canonical message from the row fields.
        parts = [
            str(row_data.get("timestamp", "")),
            str(row_data.get("tool_name", "")),
            str(row_data.get("safety_level", "")),
            str(row_data.get("action", "")),
            str(row_data.get("agent_id", "") or ""),
            str(row_data.get("printer_name", "") or ""),
            str(row_data.get("details", "") or ""),
        ]
        message = "|".join(parts).encode("utf-8")
        return hmac.new(key, message, hashlib.sha256).hexdigest()

    def log_audit(
        self,
        tool_name: str,
        safety_level: str,
        action: str,
        agent_id: str | None = None,
        printer_name: str | None = None,
        details: dict[str, Any] | None = None,
        session_id: str | None = None,
    ) -> int:
        """Record a safety audit event and return the row id.

        Each row is signed with an HMAC-SHA256 digest computed over its
        fields **and** linked to the previous row via a SHA-256 hash chain
        stored in the ``prev_hash`` column.  The HMAC detects modification
        of individual entries, while the hash chain detects *deletion* —
        removing any row breaks the chain for all subsequent entries.

        Args:
            tool_name: MCP tool name (e.g. ``"start_print"``).
            safety_level: Safety classification (``"safe"``, ``"guarded"``,
                ``"confirm"``, ``"emergency"``).
            action: What happened — ``"executed"``, ``"blocked"``,
                ``"rate_limited"``, ``"auth_denied"``, ``"preflight_failed"``,
                or ``"dry_run"``.
            agent_id: Optional identifier for the calling agent.
            printer_name: Optional printer name involved.
            details: Optional dict of extra context (args, error messages).
            session_id: Optional UUID grouping all tool calls in one agent session.
        """
        ts = time.time()
        ts_str = str(ts)
        with self._write_lock:
            details_json = json.dumps(details) if details else None
            hmac_sig = self._compute_audit_hmac(
                {
                    "timestamp": ts,
                    "tool_name": tool_name,
                    "safety_level": safety_level,
                    "action": action,
                    "agent_id": agent_id,
                    "printer_name": printer_name,
                    "details": details_json,
                }
            )

            # Fetch the hash of the most recent entry to form the chain.
            prev_row = self._conn.execute(
                "SELECT prev_hash FROM safety_audit_log ORDER BY id DESC LIMIT 1"
            ).fetchone()
            last_hash = dict(prev_row).get("prev_hash", "") if prev_row else ""

            # Compute chain hash: sha256(prev_hash | tool | action | session_id | timestamp)
            chain_input = "|".join([
                last_hash,
                tool_name,
                action,
                session_id or "",
                ts_str,
            ])
            chain_hash = hashlib.sha256(chain_input.encode("utf-8")).hexdigest()

            cur = self._conn.execute(
                """
                INSERT INTO safety_audit_log
                    (timestamp, tool_name, safety_level, action,
                     agent_id, printer_name, details, hmac_signature,
                     session_id, prev_hash)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ts,
                    tool_name,
                    safety_level,
                    action,
                    agent_id,
                    printer_name,
                    details_json,
                    hmac_sig,
                    session_id,
                    chain_hash,
                ),
            )
            self._conn.commit()
            return cur.lastrowid  # type: ignore[return-value]

    def verify_audit_log(self) -> dict[str, Any]:
        """Verify HMAC signatures **and** the SHA-256 hash chain.

        HMAC verification detects *modification* of individual entries.
        Hash-chain verification detects *deletion* — removing any row
        breaks the chain for all subsequent entries.

        :returns: Dict with ``total``, ``valid``, ``invalid`` counts,
            ``integrity`` (``"ok"`` or ``"compromised"``), plus
            ``verified`` (bool), ``total_entries`` (int),
            ``broken_at`` (int or None), and ``hash_chain_intact`` (bool).
        """
        rows = self._conn.execute("SELECT * FROM safety_audit_log ORDER BY id").fetchall()
        total = len(rows)
        valid = 0
        invalid = 0

        # Hash chain state
        hash_chain_intact = True
        broken_at: int | None = None
        last_hash = ""

        for idx, row in enumerate(rows):
            d = dict(row)

            # --- HMAC verification (existing) ---
            stored_sig = d.get("hmac_signature")
            if stored_sig is None:
                invalid += 1
            else:
                expected = self._compute_audit_hmac(
                    {
                        "timestamp": d["timestamp"],
                        "tool_name": d["tool_name"],
                        "safety_level": d["safety_level"],
                        "action": d["action"],
                        "agent_id": d.get("agent_id"),
                        "printer_name": d.get("printer_name"),
                        "details": d.get("details"),
                    }
                )
                if hmac.compare_digest(stored_sig, expected):
                    valid += 1
                else:
                    invalid += 1

            # --- Hash chain verification ---
            stored_hash = d.get("prev_hash", "")
            if stored_hash:
                # Recompute expected chain hash from previous hash + row fields.
                chain_input = "|".join([
                    last_hash,
                    d["tool_name"],
                    d["action"],
                    d.get("session_id") or "",
                    str(d["timestamp"]),
                ])
                expected_hash = hashlib.sha256(chain_input.encode("utf-8")).hexdigest()
                if stored_hash != expected_hash and hash_chain_intact:
                    hash_chain_intact = False
                    broken_at = idx
                last_hash = stored_hash
            else:
                # Legacy row without prev_hash — reset chain baseline.
                last_hash = ""

        return {
            "total": total,
            "valid": valid,
            "invalid": invalid,
            "integrity": "ok" if invalid == 0 and hash_chain_intact else "compromised",
            "verified": invalid == 0 and hash_chain_intact,
            "total_entries": total,
            "broken_at": broken_at,
            "hash_chain_intact": hash_chain_intact,
        }

    def query_audit(
        self,
        action: str | None = None,
        tool_name: str | None = None,
        session_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Query the safety audit log, newest first.

        Args:
            action: Filter by action type (e.g. ``"blocked"``).
            tool_name: Filter by tool name.
            session_id: Filter by agent session UUID.
            limit: Maximum rows to return.
        """
        clauses: list[str] = []
        params: list[Any] = []
        if action is not None:
            clauses.append("action = ?")
            params.append(action)
        if tool_name is not None:
            clauses.append("tool_name = ?")
            params.append(tool_name)
        if session_id is not None:
            clauses.append("session_id = ?")
            params.append(session_id)

        where = ""
        if clauses:
            where = "WHERE " + " AND ".join(clauses)

        params.append(limit)
        rows = self._conn.execute(
            f"SELECT * FROM safety_audit_log {where} ORDER BY id DESC LIMIT ?",
            params,
        ).fetchall()

        results: list[dict[str, Any]] = []
        for row in rows:
            d = dict(row)
            if d.get("details"):
                d["details"] = json.loads(d["details"])
            results.append(d)
        return results

    def audit_summary(self, window_seconds: float = 3600.0) -> dict[str, Any]:
        """Return a summary of audit activity within a time window.

        Args:
            window_seconds: Look-back window in seconds (default 1 hour).
        """
        cutoff = time.time() - window_seconds
        rows = self._conn.execute(
            "SELECT action, COUNT(*) as cnt FROM safety_audit_log WHERE timestamp > ? GROUP BY action",
            (cutoff,),
        ).fetchall()
        counts = {row["action"]: row["cnt"] for row in rows}

        recent_blocked = self._conn.execute(
            "SELECT tool_name, details, timestamp FROM safety_audit_log "
            "WHERE action IN ('blocked', 'rate_limited', 'auth_denied') "
            "AND timestamp > ? ORDER BY id DESC LIMIT 10",
            (cutoff,),
        ).fetchall()
        blocked_list = []
        for row in recent_blocked:
            entry = {
                "tool": row["tool_name"],
                "timestamp": row["timestamp"],
            }
            if row["details"]:
                entry["details"] = json.loads(row["details"])
            blocked_list.append(entry)

        return {
            "window_seconds": window_seconds,
            "counts": counts,
            "recent_blocked": blocked_list,
            "total": sum(counts.values()),
        }

    @staticmethod
    def _sanitize_csv_value(value: Any) -> Any:
        """Prefix cell values that could trigger spreadsheet formula injection.

        Values starting with ``=``, ``+``, ``-``, ``@``, ``\\t``, or ``\\r``
        are prefixed with a single-quote to neutralise formula evaluation in
        Excel / Google Sheets / LibreOffice Calc.
        """
        if isinstance(value, str) and value and value[0] in ("=", "+", "-", "@", "\t", "\r"):
            return "'" + value
        return value

    def export_audit_trail(
        self,
        *,
        start_time: float | None = None,
        end_time: float | None = None,
        format: str = "json",
        tool_name: str | None = None,
        action: str | None = None,
        session_id: str | None = None,
        limit: int = 10000,
        offset: int = 0,
    ) -> str:
        """Export audit trail entries as JSON or CSV.

        Args:
            start_time: Unix timestamp lower bound (inclusive).
            end_time: Unix timestamp upper bound (inclusive).
            format: ``"json"`` or ``"csv"``.
            tool_name: Filter by tool name.
            action: Filter by action type.
            session_id: Filter by session ID.
            limit: Maximum number of rows to return (default 10 000).
            offset: Number of rows to skip for pagination (default 0).

        Returns:
            Formatted string (JSON array or CSV with headers).

        Raises:
            ValueError: If *format* is not ``"json"`` or ``"csv"``.
        """
        _VALID_FORMATS = ("json", "csv")
        if format not in _VALID_FORMATS:
            raise ValueError(
                f"Unsupported export format {format!r}. "
                f"Expected one of: {', '.join(_VALID_FORMATS)}"
            )

        conditions: list[str] = []
        params: list[Any] = []

        if start_time is not None:
            conditions.append("timestamp >= ?")
            params.append(start_time)
        if end_time is not None:
            conditions.append("timestamp <= ?")
            params.append(end_time)
        if tool_name:
            conditions.append("tool_name = ?")
            params.append(tool_name)
        if action:
            conditions.append("action = ?")
            params.append(action)
        if session_id:
            conditions.append("session_id = ?")
            params.append(session_id)

        where = f" WHERE {' AND '.join(conditions)}" if conditions else ""
        sql = f"SELECT * FROM safety_audit_log{where} ORDER BY timestamp DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])

        rows = self._conn.execute(sql, params).fetchall()
        row_dicts = [dict(r) for r in rows]

        if format == "csv":
            import csv
            import io

            output = io.StringIO()
            if row_dicts:
                # Sanitise cell values against formula injection.
                sanitised = [
                    {k: self._sanitize_csv_value(v) for k, v in row.items()}
                    for row in row_dicts
                ]
                writer = csv.DictWriter(output, fieldnames=sanitised[0].keys())
                writer.writeheader()
                writer.writerows(sanitised)
            return output.getvalue()

        # Default: JSON
        import json as json_mod

        return json_mod.dumps(row_dicts, indent=2, default=str)

    # ------------------------------------------------------------------
    # Snapshot persistence
    # ------------------------------------------------------------------

    def save_snapshot(
        self,
        printer_name: str,
        image_path: str,
        *,
        job_id: str | None = None,
        phase: str = "unknown",
        image_size_bytes: int | None = None,
        analysis: str | None = None,
        agent_notes: str | None = None,
        confidence: float | None = None,
        completion_pct: float | None = None,
    ) -> int:
        """Persist a snapshot record and return its row ID.

        :param printer_name: Printer that captured the snapshot.
        :param image_path: Filesystem path to the saved image file.
        :param job_id: Associated print job ID (if known).
        :param phase: Print phase at capture time (e.g. "first_layer", "mid_print", "final_layer").
        :param image_size_bytes: Size of the image file in bytes.
        :param analysis: JSON-encoded analysis result from vision model.
        :param agent_notes: Free-form notes from the monitoring agent.
        :param confidence: Vision model confidence score (0.0–1.0).
        :param completion_pct: Print completion percentage at capture time.
        :returns: The auto-incremented snapshot row ID.
        """
        with self._write_lock:
            cur = self._conn.execute(
                """
                INSERT INTO snapshots
                    (job_id, printer_name, phase, image_path, image_size_bytes,
                     analysis, agent_notes, confidence, completion_pct, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    printer_name,
                    phase,
                    image_path,
                    image_size_bytes,
                    analysis,
                    agent_notes,
                    confidence,
                    completion_pct,
                    time.time(),
                ),
            )
            self._conn.commit()
            return cur.lastrowid

    def get_snapshots(
        self,
        *,
        job_id: str | None = None,
        printer_name: str | None = None,
        phase: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Query snapshot records with optional filters.

        :param job_id: Filter by job ID.
        :param printer_name: Filter by printer name.
        :param phase: Filter by capture phase.
        :param limit: Maximum number of records to return.
        :returns: List of snapshot dicts, newest first.
        """
        clauses: list[str] = []
        params: list[Any] = []
        if job_id is not None:
            clauses.append("job_id = ?")
            params.append(job_id)
        if printer_name is not None:
            clauses.append("printer_name = ?")
            params.append(printer_name)
        if phase is not None:
            clauses.append("phase = ?")
            params.append(phase)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        rows = self._conn.execute(
            f"SELECT * FROM snapshots{where} ORDER BY created_at DESC LIMIT ?",
            params,
        ).fetchall()
        return [dict(r) for r in rows]

    def delete_snapshots(
        self,
        *,
        job_id: str | None = None,
        older_than: float | None = None,
    ) -> int:
        """Delete snapshot records matching filters. Returns count deleted.

        :param job_id: Delete snapshots for this job.
        :param older_than: Delete snapshots created before this Unix timestamp.
        :returns: Number of rows deleted.
        """
        clauses: list[str] = []
        params: list[Any] = []
        if job_id is not None:
            clauses.append("job_id = ?")
            params.append(job_id)
        if older_than is not None:
            clauses.append("created_at < ?")
            params.append(older_than)
        if not clauses:
            return 0
        where = " WHERE " + " AND ".join(clauses)
        with self._write_lock:
            cur = self._conn.execute(f"DELETE FROM snapshots{where}", params)
            self._conn.commit()
            return cur.rowcount

    # ------------------------------------------------------------------
    # Fulfillment order helpers
    # ------------------------------------------------------------------

    def list_active_fulfillment_orders(self) -> list[dict[str, Any]]:
        """Return fulfillment orders that are not yet delivered/failed/cancelled."""
        rows = self._conn.execute(
            "SELECT * FROM fulfillment_orders "
            "WHERE status NOT IN ('delivered', 'completed', 'failed', 'cancelled', 'canceled') "
            "ORDER BY created_at DESC"
        ).fetchall()
        return [dict(r) for r in rows]

    def update_fulfillment_order_status(self, order_id: str, status: str) -> None:
        """Update the status of a fulfillment order."""
        with self._write_lock:
            self._conn.execute(
                "UPDATE fulfillment_orders SET status = ?, updated_at = ? WHERE order_id = ?",
                (status, time.time(), order_id),
            )
            self._conn.commit()

    # ------------------------------------------------------------------

    def close(self) -> None:
        """Close the database connection, once no write or locked read is in
        flight on another thread."""
        with self._write_lock:
            self._conn.close()

    @property
    def path(self) -> str:
        """The filesystem path of the database file."""
        return self._db_path


# ---------------------------------------------------------------------------
# Module-level singleton
# ---------------------------------------------------------------------------

_db: KilnDB | None = None
_db_lock = threading.Lock()


def _db_path_in_force() -> str:
    """The database path the environment names right now, as the constructor resolves it."""
    return _redirect_if_test_runner(os.environ.get("KILN_DB_PATH", _DEFAULT_DB_PATH))


def _stale(db: KilnDB | None, wanted: str) -> bool:
    return db is None or db._db_path != wanted


def db_if_open() -> KilnDB | None:
    """The module-level :class:`KilnDB` singleton when this process has
    already opened it for the path in force, else ``None``.  Never opens or
    builds one, so a reader on a tool's way out costs no schema setup."""
    held = _db
    return None if _stale(held, _db_path_in_force()) else held


def get_db() -> KilnDB:
    """Return the module-level :class:`KilnDB` singleton.

    The instance is lazily created on first call, under a lock: two
    threads reaching an uninitialized DB at the same time (a background
    worker plus the caller that spawned it) would otherwise each build a
    ``KilnDB`` and run schema setup on the same file, and the loser gets
    "database is locked" — a failure that lands in whichever feature
    happened to be on the background thread.

    The instance answers for the path the environment names NOW.  A
    background thread that starts building the singleton just before
    ``KILN_DB_PATH`` changes finishes after it, and the caller who changed
    the path (a test binding its own file, or one that reset the singleton
    while that build was in flight) would otherwise be handed a database
    bound to the old path and read nothing it wrote.
    """
    global _db
    wanted = _db_path_in_force()
    if _stale(_db, wanted):
        with _db_lock:
            if _stale(_db, wanted):
                _db = KilnDB()
    return _db
