"""PostgreSQL backend (Supabase) — an OPTIONAL, additive alternative to the
default SQLite backend in db.py.

It is selected ONLY when ``OUTREACH_PG_DSN`` is set (see config.py). When it
is unset — every local run and the whole test suite — this module is never
imported and ``psycopg`` is never required. That keeps the project's
zero-dependency, SQLite-first design intact for local use.

Why a translation shim instead of rewriting every query? The models/auth/
csv_io layers issue ~100 SQLite-dialect statements through a
``sqlite3.Connection``-shaped API (``conn.execute(sql, params).fetchone()``,
positional AND keyed row access, ``cur.lastrowid``, and raw
``BEGIN IMMEDIATE``/``COMMIT``/``ROLLBACK`` for the atomic() gate). This
module provides a connection object with the same surface, translating each
statement to Postgres on the way through, so the callers stay unchanged.

Testing note: the default test run uses SQLite. tests/pg_suite.py runs the same
suite against a real Postgres server; run it after changing SQL or this module.
"""
from __future__ import annotations

import itertools
import re
import sqlite3
import threading
import time
from typing import Any, Iterable, Iterator, Sequence

from . import config


# --------------------------------------------------------------------------
# Row type: behaves like sqlite3.Row — int index, str key, and dict(row).
# --------------------------------------------------------------------------
class Row:
    """Hybrid row: ``row[0]`` (positional), ``row["col"]`` (keyed), and
    ``dict(row)`` (mapping protocol via keys()+__getitem__)."""

    __slots__ = ("_fields", "_values", "_index")

    def __init__(self, fields: Sequence[str], values: Sequence[Any]) -> None:
        self._fields = fields
        self._values = values
        self._index = {name: i for i, name in enumerate(fields)}

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, int):
            return self._values[key]
        return self._values[self._index[key]]

    def keys(self) -> list[str]:
        return list(self._fields)

    def __iter__(self) -> Iterator[Any]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)


def _row_factory(cursor: Any):
    """psycopg3 row factory: map each value sequence to a Row."""
    desc = cursor.description
    fields = [c.name for c in desc] if desc else []

    def make(values: Sequence[Any]) -> Row:
        return Row(fields, values)

    return make


# --------------------------------------------------------------------------
# SQLite -> Postgres statement translation.
# --------------------------------------------------------------------------
_RETURNING_RE = re.compile(r"\breturning\b", re.IGNORECASE)

# SQLite datetime() -> Postgres. Two forms appear in our SQL:
#   datetime('now' [, '-13 days' ...])  -> current UTC (plus/minus intervals),
#                                          rendered as 'YYYY-MM-DD HH24:MI:SS'
#   datetime(<column/expr>)             -> that value cast to a timestamp and
#                                          rendered the same way, so both sides
#                                          of a comparison share one canonical
#                                          text shape (handles stored values
#                                          that use a 'T' separator).
# No datetime() call in our SQL nests parentheses, so a non-paren body match is
# sufficient.
_DATETIME_CALL_RE = re.compile(r"datetime\(\s*([^()]*?)\s*\)", re.IGNORECASE)
_DATETIME_MOD_RE = re.compile(r"^'\s*([+-]?\d+)\s+([A-Za-z]+)\s*'$")
_DATETIME_FMT = "'YYYY-MM-DD HH24:MI:SS'"


def _sub_datetime(match: "re.Match[str]") -> str:
    args = [a.strip() for a in match.group(1).split(",")]
    first = args[0]
    if first.lower() == "'now'":
        expr = "(now() AT TIME ZONE 'UTC')"
        for mod in args[1:]:
            mm = _DATETIME_MOD_RE.match(mod)
            if mm:
                expr = f"({expr} + interval '{mm.group(1)} {mm.group(2)}')"
        return f"to_char({expr}, {_DATETIME_FMT})"
    return f"to_char(({first})::timestamp, {_DATETIME_FMT})"


def _qmark_to_pct(sql: str) -> str:
    """Replace each ``?`` placeholder with ``%s``. Our SQL never contains a
    literal ``?`` inside a string literal, and no literal ``%`` (LIKE wildcards
    live in the *parameter values*, not the SQL text), so this is safe."""
    return sql.replace("?", "%s")


def translate(sql: str) -> str:
    out = sql
    # INSERT OR IGNORE -> INSERT ... ON CONFLICT DO NOTHING
    out = re.sub(r"INSERT\s+OR\s+IGNORE\s+INTO", "INSERT INTO", out, flags=re.IGNORECASE)
    insert_or_ignore = out is not sql and "ON CONFLICT" not in out.upper() \
        and bool(re.search(r"INSERT\s+OR\s+IGNORE", sql, re.IGNORECASE))
    # datetime('now' [, modifiers]) and datetime(expr)
    out = _DATETIME_CALL_RE.sub(_sub_datetime, out)
    # IFNULL(a, b) is SQLite-only; Postgres spells it COALESCE(a, b).
    out = re.sub(r"\bIFNULL\s*\(", "COALESCE(", out, flags=re.IGNORECASE)
    # placeholders
    out = _qmark_to_pct(out)
    if insert_or_ignore:
        out = out.rstrip().rstrip(";") + " ON CONFLICT DO NOTHING"
    return out


# --------------------------------------------------------------------------
# Cursor + connection wrappers mimicking the sqlite3 surface the app uses.
# --------------------------------------------------------------------------
class _Cursor:
    def __init__(self, pgcur: Any, lastrowid: Any) -> None:
        self._cur = pgcur
        self.lastrowid = lastrowid

    @property
    def rowcount(self) -> int:
        # sqlite3 exposes rows affected by the last UPDATE/DELETE as rowcount;
        # the app relies on it (e.g. message approve, unlock). psycopg provides
        # the same, so delegate. -1 if the underlying cursor has none.
        return getattr(self._cur, "rowcount", -1)

    def fetchone(self) -> Row | None:
        return self._cur.fetchone()

    def fetchall(self) -> list[Row]:
        return self._cur.fetchall()

    def __iter__(self) -> Iterator[Row]:
        return iter(self._cur.fetchall())


# Tables whose primary key is not an `id` column: `RETURNING id` would fail.
_NO_ID_TABLES = {"secrets", "ai_keys", "enrich_keys", "workspace_members",
                 "contact_list_members", "app_schema", "followup_approvals",
                 "campaign_removed", "campaign_people"}
_INSERT_RE = re.compile(r"^\s*INSERT\s+INTO\s+(\w+)", re.IGNORECASE)

_PING_AFTER = 20.0      # seconds idle before a connection is checked again
_MAX_IDLE = 2           # spare connections one instance keeps between requests


class _Link:
    """One physical connection plus its transaction state."""

    __slots__ = ("pg", "in_tx", "used", "serial")
    _serials = itertools.count(1)

    def __init__(self, pg: Any) -> None:
        self.pg, self.in_tx, self.used = pg, False, time.time()
        self.serial = next(self._serials)     # unlike id(), never reused


class PgConnection:
    """psycopg3 dressed up as the sqlite3.Connection the app expects. Normal
    statements run in autocommit; the atomic() gate's raw BEGIN/COMMIT/ROLLBACK
    are intercepted to drive a real transaction.

    One of these lives as long as its server instance, so it has to survive
    what a long-lived process meets:
    * The database or its pooler drops idle connections. A link idle for a
      while is checked before use and replaced if it is dead; without that,
      every later request on the instance would fail.
    * One instance can serve several requests at once. Each thread uses its own
      link, so one request's transaction never absorbs (or rolls back) another
      request's writes. Server threads hand theirs back with release()."""

    def __init__(self, connect_fn: Any) -> None:
        self._connect = connect_fn
        self._local = threading.local()
        self._lock = threading.Lock()
        self._idle: list[_Link] = []

    # -- links ---------------------------------------------------------------
    def _link(self) -> _Link:
        link = getattr(self._local, "link", None)
        if link is None:
            with self._lock:
                link = self._idle.pop() if self._idle else None
            if link is None:
                link = _Link(self._connect())
            self._local.link = link
        if not link.in_tx and (link.pg.closed
                               or time.time() - link.used > _PING_AFTER):
            if not self._alive(link):
                self._discard(link)
                link = self._local.link = _Link(self._connect())
        link.used = time.time()
        return link

    @staticmethod
    def _alive(link: _Link) -> bool:
        if link.pg.closed:
            return False
        try:
            link.pg.execute("SELECT 1")
            return True
        except Exception:
            return False

    @staticmethod
    def _discard(link: _Link) -> None:
        try:
            link.pg.close()
        except Exception:
            pass

    def release(self) -> None:
        """Hand this thread's link back at the end of a request."""
        link = getattr(self._local, "link", None)
        if link is None:
            return
        self._local.link = None
        if link.in_tx or link.pg.closed:      # never reuse an unknown state
            self._discard(link)
            return
        with self._lock:
            if len(self._idle) < _MAX_IDLE:
                self._idle.append(link)
                return
        self._discard(link)

    def tx_key(self) -> int:
        """Identity of this thread's transaction scope (see db.atomic)."""
        return self._link().serial

    # -- transaction control intercepts (used by db.atomic / safe_commit) --
    def _end(self, link: _Link, how: str) -> None:
        try:
            getattr(link.pg, how)()
            link.pg.autocommit = True
            link.in_tx = False
        except Exception:
            if link.pg.closed:                # gone: the server rolled it back
                link.in_tx = False
            raise

    def execute(self, sql: str, params: Iterable[Any] = ()) -> _Cursor:
        import psycopg
        stripped = sql.strip().upper()
        link = self._link()
        # Transaction-control statements issued by the atomic() gate.
        if stripped.startswith("BEGIN"):
            link.pg.autocommit = False
            link.in_tx = True
            return _Cursor(_NullCur(), None)
        if stripped in ("COMMIT", "ROLLBACK"):
            self._end(link, stripped.lower())
            return _Cursor(_NullCur(), None)

        statement = translate(sql)
        table = _INSERT_RE.match(statement)
        want_id = (table is not None and table.group(1).lower() not in _NO_ID_TABLES
                   and not _RETURNING_RE.search(statement))
        if want_id:
            statement = statement.rstrip().rstrip(";") + " RETURNING id"
        args = tuple(params) if params else None

        def run(target: _Link) -> Any:
            cur = target.pg.cursor(row_factory=_row_factory)
            cur.execute(statement, args)
            return cur

        try:
            cur = run(link)
        except psycopg.IntegrityError as e:
            # Callers catch the sqlite3 name, whichever backend is in use.
            raise sqlite3.IntegrityError(str(e)) from e
        except psycopg.OperationalError:
            # The link died under us. Reads are safe to repeat on a new one; a
            # write may already have landed, so it is reported, not repeated.
            if link.in_tx or not link.pg.closed or not stripped.startswith("SELECT"):
                raise
            link = self._local.link = _Link(self._connect())
            cur = run(link)
        lastrowid = None
        if want_id and cur.description is not None:
            row = cur.fetchone()
            lastrowid = row[0] if row is not None else None
        return _Cursor(cur, lastrowid)

    def executescript(self, script: str) -> None:
        # Schema/DDL: no params, multiple statements.
        with self._link().pg.cursor() as cur:
            cur.execute(translate(script))

    def commit(self) -> None:
        # Outside atomic(), autocommit already persisted the write; inside it,
        # the gate owns the commit. Nothing to do either way.
        return None

    def rollback(self) -> None:
        """sqlite3 callers use this to close the implicit transaction a
        no-match UPDATE leaves open. Autocommit has none; inside atomic() the
        gate owns the outcome."""
        return None

    def close(self) -> None:
        link = getattr(self._local, "link", None)
        self._local.link = None
        with self._lock:
            links, self._idle = self._idle + ([link] if link else []), []
        for each in links:
            self._discard(each)


class _NullCur:
    """Stand-in cursor for control statements (no result set)."""

    rowcount = -1

    def fetchone(self) -> None:
        return None

    def fetchall(self) -> list[Any]:
        return []


# Exposed so db.py can catch backend errors generically in the atomic() gate.
def error_types() -> tuple[type[BaseException], ...]:
    try:
        import psycopg  # type: ignore
        return (psycopg.Error,)
    except Exception:  # pragma: no cover - driver absent
        return ()


def _open() -> Any:
    import psycopg  # imported lazily; only when the PG backend is selected

    # Bounded waits: a connection that silently died (a frozen instance, a
    # restarted pooler) must fail quickly, not hang the request.
    pg = psycopg.connect(config.PG_DSN, autocommit=True, connect_timeout=10,
                         keepalives_idle=30, tcp_user_timeout=15000)
    # Supabase's transaction pooler (port 6543) does not support server-side
    # prepared statements; disabling them keeps that mode working.
    pg.prepare_threshold = None
    return pg


def _ensure_schema(conn: PgConnection) -> None:
    """Apply schema_pg.sql once per schema version, not on every connect.

    Even no-op DDL (CREATE INDEX IF NOT EXISTS, ADD COLUMN IF NOT EXISTS) takes
    table locks, so running it on every cold start made new instances queue
    behind any open transaction. The applied version is recorded, and one
    instance at a time applies a new one."""
    import hashlib
    schema = config.SCHEMA_PG_PATH.read_text(encoding="utf-8")
    version = hashlib.sha256(schema.encode("utf-8")).hexdigest()
    exists = conn.execute(
        "SELECT 1 FROM information_schema.tables "
        "WHERE table_schema=current_schema() AND table_name='app_schema'").fetchone()
    if exists and conn.execute("SELECT 1 FROM app_schema WHERE version=?",
                               (version,)).fetchone():
        return
    conn.execute("BEGIN")
    try:
        conn.execute("SELECT pg_advisory_xact_lock(727274)")
        conn.executescript("CREATE TABLE IF NOT EXISTS app_schema ("
                           "version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)")
        if not conn.execute("SELECT 1 FROM app_schema WHERE version=?",
                            (version,)).fetchone():
            conn.executescript(schema)
            conn.execute("INSERT INTO app_schema (version, applied_at) "
                         "VALUES (?, datetime('now'))", (version,))
        conn.execute("COMMIT")
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise


def connect() -> PgConnection:
    """Open a Supabase/Postgres connection and ensure the schema exists."""
    conn = PgConnection(_open)
    _ensure_schema(conn)
    from . import db as dbmod
    dbmod.backfill_owners(conn)   # assign legacy prospect data to one owner
    return conn
