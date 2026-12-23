"""SQLite connection management and schema initialization.

Connections use `sqlite3.Row` so rows behave like dicts. Foreign keys are
enabled per-connection. The server opens one connection per API request:
threads sharing one corrupt each other's statements and transactions.

Also provides the transaction gate used by the models layer:

* ``safe_commit(conn)`` — what models call instead of ``conn.commit()``.
  Behaves identically, EXCEPT while an ``atomic(conn)`` block is open on
  the same connection, when the commit is deferred: the atomic block owns
  transaction control.
* ``atomic(conn)`` — runs a block inside one BEGIN IMMEDIATE …
  COMMIT/ROLLBACK unit. The emptiness check + seeding in seed.py relies on
  it: no concurrent writer can slip a row between the check and the seed,
  and any failure rolls the whole unit back.

The gate is keyed per connection object (id + strong reference while open,
always removed on exit), so normal code paths are untouched and there is
no global toggle.
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Iterator

from . import config


def connect(db_path: Path | str | None = None) -> sqlite3.Connection:
    """Open a connection and ensure the schema exists.

    When ``OUTREACH_PG_DSN`` is configured and no explicit ``db_path`` is
    given, the Postgres/Supabase backend is used instead of SQLite (the
    returned object presents the same surface the models rely on). An
    explicit ``db_path`` always selects SQLite — the test suite depends on
    this to stay on isolated local databases."""
    if db_path is None and config.USE_PG:
        from . import pg
        return pg.connect()  # type: ignore[return-value]
    path = Path(db_path) if db_path is not None else config.DB_PATH
    if str(path) != ":memory:":
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = open_sqlite(path)
    conn.execute("PRAGMA journal_mode = WAL")
    init_schema(conn)
    return conn


def open_sqlite(path: Path | str) -> sqlite3.Connection:
    """A connection to a database whose schema is already in place."""
    conn = sqlite3.connect(str(path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    schema = config.SCHEMA_PATH.read_text(encoding="utf-8")
    conn.executescript(schema)
    conn.commit()
    # Bring databases created by older builds up to date (idempotent).
    from . import migrations
    migrations.migrate(conn)
    backfill_owners(conn)


def backfill_owners(conn) -> None:
    """Assign legacy (owner-less) prospect data to a single owner so per-member
    isolation is complete once this runs. The owner is OUTREACH_LEGACY_OWNER if
    set, else the first-registered account. Idempotent (only touches NULLs) and
    never raises — enrichment of ownership must not block startup. Runs on both
    SQLite and Postgres connects. Does nothing until there is a user and some
    owner-less rows (so fresh test databases are untouched)."""
    import os
    try:
        owner = (os.environ.get("OUTREACH_LEGACY_OWNER") or "").strip()
        if not owner:
            row = conn.execute("SELECT email FROM users ORDER BY id LIMIT 1").fetchone()
            owner = (row[0] if row else "") or ""
        if not owner:
            return
        for table in ("companies", "contacts", "campaigns"):
            conn.execute(
                f"UPDATE {table} SET owner_email=? WHERE owner_email IS NULL",
                (owner,))
        conn.commit()
    except Exception:
        pass


def row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def rows_to_list(rows: Iterable[sqlite3.Row]) -> list[dict[str, Any]]:
    return [dict(r) for r in rows]


# --- small JSON helpers for columns that store JSON text ---

def load_json(value: str | None, default: Any) -> Any:
    if not value:
        return default
    try:
        return json.loads(value)
    except (ValueError, TypeError):
        return default


def dump_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


# --------------------------------------------------------------------------
# Transaction gate: connection-scoped commit deferral (see module docstring).
#
# Simple, no-nesting design:
# * atomic(conn) runs ONE BEGIN IMMEDIATE ... COMMIT/ROLLBACK unit. Nested
#   atomic() calls are REJECTED with RuntimeError before the inner body can
#   run a single write — no savepoint complexity, no partial-write leakage.
#   (No application path currently nests; seed_if_empty is the only caller.)
# * models code commits via safe_commit(conn), which defers while an atomic
#   block is open on that connection.
# * On any verified-inoperable state (COMMIT failed and an emergency
#   ROLLBACK also failed, so the transaction's state cannot be confirmed),
#   the connection is QUARANTINED: safe_commit refuses to commit until a
#   fresh atomic() proves the old transaction is gone (BEGIN succeeds).
# --------------------------------------------------------------------------

# id(conn) -> strong reference while an atomic block is open. The strong
# reference prevents id() reuse mid-block; entries are always removed in
# atomic()'s finally, so the dict stays bounded.
_atomic_blocks: dict[int, sqlite3.Connection] = {}

# id(conn) -> strong reference. Quarantine: set when the transaction's
# state could NOT be definitively verified as ended (failed COMMIT and
# failed emergency ROLLBACK). All commits through safe_commit are refused
# while set; cleared by a verified end or a fresh successful BEGIN.
_rollback_only: dict[int, sqlite3.Connection] = {}


# Backend error types the atomic() gate treats as "transaction end could not
# be verified". SQLite always; Postgres errors added when that backend is in
# use (so a failed COMMIT/ROLLBACK on Supabase also triggers quarantine).
_DB_ERRORS: tuple[type[BaseException], ...] = (sqlite3.Error,)
if config.USE_PG:
    from . import pg as _pg
    _DB_ERRORS = _DB_ERRORS + _pg.error_types()


class RollbackOnlyError(RuntimeError):
    """A quarantined transaction refused a commit (fail-closed)."""


def _key(conn) -> int:
    """Identity of the transaction scope. Postgres gives each thread its own
    link under one shared connection object, so it names the scope itself."""
    scope = getattr(conn, "tx_key", None)
    return scope() if scope else id(conn)


def safe_commit(conn: sqlite3.Connection) -> None:
    """Models-layer commit: identical to conn.commit(), except that inside
    an open atomic(conn) block the commit is deferred — the block owns
    transaction control for its connection — and a quarantined connection
    refuses to commit at all (fail-closed)."""
    if _key(conn) in _rollback_only:
        raise RollbackOnlyError(
            "connection is quarantined after an unverified transaction end; "
            "commit refused until the state is confirmed")
    if _key(conn) in _atomic_blocks:
        return
    conn.commit()


@contextmanager
def atomic(conn: sqlite3.Connection) -> Iterator[None]:
    """Run a block inside one BEGIN IMMEDIATE ... COMMIT/ROLLBACK unit.

    All writes made through `conn` during the block — including those made
    by models functions that call safe_commit — commit together or not at
    all.

    Failure safety:
    * Nesting is rejected up front: a nested atomic() raises RuntimeError
      BEFORE its body runs, so no inner write can ever execute inside the
      outer transaction without owning its own unit.
    * BEGIN runs BEFORE registration: if it fails (e.g. database locked),
      no gate entry exists, later safe_commit calls still commit, and a
      retry is clean.
    * On failure the block attempts one ROLLBACK. If that rollback cannot
      be verified (sqlite3.Error), the connection is quarantined so no
      commit can land through safe_commit until the state is confirmed.
    * On success a failed COMMIT quarantines first (no further writes may
      commit), then attempts a verified emergency ROLLBACK (this block is
      the sole owner of the transaction). The original error is re-raised
      untouched in every failure path.
    * The finally block always removes the gate entry, even when COMMIT or
      ROLLBACK raised. Quarantine persists until a verified end or the
      next atomic() (whose successful BEGIN proves the old transaction is
      gone), which clears it.
    """
    key = _key(conn)    # fixed for the whole block, even if the link is lost
    if key in _atomic_blocks:
        # Reject BEFORE the inner body runs: no inner write may execute
        # inside the outer transaction without owning its own unit.
        raise RuntimeError(
            "atomic(): nested blocks are not supported on this connection; "
            "refused before any inner write executed")
    conn.execute("BEGIN IMMEDIATE")   # before registration: no leak on failure
    _atomic_blocks[key] = conn   # strong ref prevents id reuse mid-block
    # Any surviving quarantine flag is provably stale here: BEGIN succeeding
    # demonstrates the previous transaction is definitively gone.
    _rollback_only.pop(key, None)
    try:
        yield
    except BaseException:
        try:
            conn.execute("ROLLBACK")
            _rollback_only.pop(key, None)   # verified end
        except _DB_ERRORS:
            # Cannot verify the transaction ended: quarantine so no later
            # commit can land through safe_commit.
            _rollback_only[key] = conn
        raise   # the caller's original exception, preserved
    else:
        try:
            conn.execute("COMMIT")
            _rollback_only.pop(key, None)   # verified end
        except _DB_ERRORS:
            # COMMIT failed: the transaction may still be live. Quarantine
            # FIRST so nothing else can commit, then — as sole owner — try
            # to end it for real.
            _rollback_only[key] = conn
            try:
                conn.execute("ROLLBACK")
                _rollback_only.pop(key, None)   # verified end
            except _DB_ERRORS:
                pass   # quarantine persists until a fresh BEGIN confirms
            raise   # the original error, preserved
    finally:
        _atomic_blocks.pop(key, None)


# --------------------------------------------------------------------------
# Set-based writes. The hosted database is a network round trip away, so work
# that grows with the number of contacts must not issue a statement per row.
# --------------------------------------------------------------------------
_CHUNK = 500


def _chunks(rows: list) -> Iterator[list]:
    for i in range(0, len(rows), _CHUNK):
        yield rows[i:i + _CHUNK]


def _values(rows: list) -> tuple[str, list]:
    one = "(" + ",".join("?" for _ in rows[0]) + ")"
    return ",".join([one] * len(rows)), [v for r in rows for v in r]


def insert_many(conn, table: str, columns: str, rows: Iterable[tuple],
                suffix: str = "") -> int:
    """Insert rows a chunk at a time; returns how many were written. Table,
    columns and suffix are code literals, never user input."""
    written = 0
    for part in _chunks([tuple(r) for r in rows]):
        sql, args = _values(part)
        cur = conn.execute(
            f"INSERT INTO {table} ({columns}) VALUES {sql} {suffix}", args)
        written += max(0, cur.rowcount)
    return written


def update_many(conn, sql: str, rows: Iterable[tuple]) -> int:
    """Run ``sql`` once per chunk. ``{rows}`` in it becomes a VALUES list whose
    columns are named column1, column2, ... on both backends."""
    changed = 0
    for part in _chunks([tuple(r) for r in rows]):
        values, args = _values(part)
        changed += max(0, conn.execute(sql.replace("{rows}", f"(VALUES {values})"),
                                       args).rowcount)
    return changed
