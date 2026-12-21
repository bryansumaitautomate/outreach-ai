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

Testing note: this path could not be exercised in the authoring environment
(no Postgres driver installable there). It is written to be verified against
Supabase on deploy. The SQLite backend remains the canonical, tested one.
"""
from __future__ import annotations

import re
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
_DATETIME_NOW = "to_char((now() AT TIME ZONE 'UTC'), 'YYYY-MM-DD HH24:MI:SS')"
_INSERT_RE = re.compile(r"^\s*INSERT\s+INTO", re.IGNORECASE)
_RETURNING_RE = re.compile(r"\breturning\b", re.IGNORECASE)
# datetime('now') -> UTC text in SQLite's shape; datetime(x) -> x (plain TEXT
# compare works because timestamps are fixed-width 'YYYY-MM-DD HH:MM:SS').
_DATETIME_NOW_RE = re.compile(r"datetime\(\s*'now'\s*\)", re.IGNORECASE)
_DATETIME_EXPR_RE = re.compile(r"datetime\(\s*([^')][^)]*)\)", re.IGNORECASE)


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
    # datetime('now') and datetime(expr)
    out = _DATETIME_NOW_RE.sub(_DATETIME_NOW, out)
    out = _DATETIME_EXPR_RE.sub(r"\1", out)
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

    def fetchone(self) -> Row | None:
        return self._cur.fetchone()

    def fetchall(self) -> list[Row]:
        return self._cur.fetchall()

    def __iter__(self) -> Iterator[Row]:
        return iter(self._cur.fetchall())


class PgConnection:
    """A psycopg3 connection dressed up as the sqlite3.Connection the app
    expects. Normal statements run in autocommit; the atomic() gate's raw
    BEGIN/COMMIT/ROLLBACK are intercepted to drive a real transaction."""

    def __init__(self, pg: Any) -> None:
        self._pg = pg
        self._in_tx = False

    # -- transaction control intercepts (used by db.atomic / safe_commit) --
    def _begin(self) -> None:
        self._pg.autocommit = False
        self._in_tx = True

    def _commit_tx(self) -> None:
        self._pg.commit()
        self._pg.autocommit = True
        self._in_tx = False

    def _rollback_tx(self) -> None:
        self._pg.rollback()
        self._pg.autocommit = True
        self._in_tx = False

    def execute(self, sql: str, params: Iterable[Any] = ()) -> _Cursor:
        stripped = sql.strip().upper()
        # Transaction-control statements issued by the atomic() gate.
        if stripped.startswith("BEGIN"):
            self._begin()
            return _Cursor(_NullCur(), None)
        if stripped == "COMMIT":
            self._commit_tx()
            return _Cursor(_NullCur(), None)
        if stripped == "ROLLBACK":
            self._rollback_tx()
            return _Cursor(_NullCur(), None)

        statement = translate(sql)
        want_id = bool(_INSERT_RE.match(statement)) and not _RETURNING_RE.search(statement)
        if want_id:
            statement = statement.rstrip().rstrip(";") + " RETURNING id"

        cur = self._pg.cursor(row_factory=_row_factory)
        cur.execute(statement, tuple(params) if params else None)
        lastrowid = None
        if want_id and cur.description is not None:
            try:
                row = cur.fetchone()
                lastrowid = row[0] if row is not None else None
            except Exception:
                lastrowid = None
        return _Cursor(cur, lastrowid)

    def executescript(self, script: str) -> None:
        # Schema/DDL: no params, multiple statements. Run with autocommit.
        was = self._pg.autocommit
        self._pg.autocommit = True
        with self._pg.cursor() as cur:
            cur.execute(translate(script))
        self._pg.autocommit = was

    def commit(self) -> None:
        # safe_commit() path. Inside an atomic() tx this is deferred by the
        # gate and never reaches here; outside one, autocommit already
        # persisted the write, so commit() is a harmless no-op.
        if self._in_tx:
            self._pg.commit()

    def close(self) -> None:
        try:
            self._pg.close()
        except Exception:
            pass


class _NullCur:
    """Stand-in cursor for control statements (no result set)."""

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


def connect() -> PgConnection:
    """Open a Supabase/Postgres connection and ensure the schema exists."""
    import psycopg  # imported lazily; only when the PG backend is selected

    pg = psycopg.connect(config.PG_DSN, autocommit=True)
    # Supabase's transaction pooler (port 6543) does not support server-side
    # prepared statements; disabling them keeps that mode working.
    try:
        pg.prepare_threshold = None
    except Exception:
        pass
    conn = PgConnection(pg)
    schema = config.SCHEMA_PG_PATH.read_text(encoding="utf-8")
    conn.executescript(schema)
    # No PRAGMA user_version migrations: schema_pg.sql already carries the
    # current column set (incl. events.actor), so a fresh DB is up to date.
    return conn
