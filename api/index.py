"""Vercel serverless entry point.

Vercel's Python runtime imports this module and serves requests through the
``handler`` class (a ``BaseHTTPRequestHandler`` subclass). We reuse the
exact same request handler the local server uses, so routing, the JSON API,
static serving, the membership gate and the safeguards are identical — only
the deployment wrapper differs.

Two things are arranged before the app is imported:

* ``OUTREACH_PUBLIC=1`` — hosted mode: the loopback-only Host restriction is
  relaxed and the CSRF guard becomes a strict same-origin check, and the
  session cookie gains ``Secure`` (Vercel terminates TLS). See server.py.
* ``OUTREACH_DB=/tmp/outreach.db`` — Vercel's filesystem is read-only except
  ``/tmp``, which is also EPHEMERAL (per-instance, cleared on cold start and
  not shared between concurrent instances). That is fine for a single
  reviewer clicking through a demo, but it is NOT durable storage: accounts
  and data can reset between cold starts. For real persistence, point the
  data layer at a hosted database — see DEPLOY.md. Nothing here pretends the
  ephemeral store is durable.

A connection is opened once per warm instance (and the synthetic demo data
seeded if the database is empty), then reused across warm invocations so a
reviewer's session survives within that instance.
"""
import os
import sys

# Make the repo root importable (this file lives in api/, the package in
# outreach/ at the repo root).
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("OUTREACH_PUBLIC", "1")
# Shared demo: let reviewers create their own account from the login screen.
# Override by setting OUTREACH_OPEN_SIGNUP=0 in the Vercel project to make the
# workspace invite-only again.
os.environ.setdefault("OUTREACH_OPEN_SIGNUP", "1")
# Ephemeral fallback store. If OUTREACH_PG_DSN is set in the Vercel project's
# environment, db.connect() uses the Postgres/Supabase backend instead and
# this SQLite path is ignored — that is the durable configuration.
os.environ.setdefault("OUTREACH_DB", "/tmp/outreach.db")

from outreach import config, db  # noqa: E402
from outreach import seed as seedmod  # noqa: E402
from outreach.server import Handler  # noqa: E402

# One connection per warm instance; schema + migrations run on connect.
_conn = db.connect()
try:
    seedmod.seed_if_empty(_conn)
except Exception as exc:  # pragma: no cover - demo seeding is best-effort
    print(f"[vercel] demo seed skipped: {exc!r}")

# Vercel invokes the class literally named `handler` (its entrypoint
# detection looks for a top-level `app`/`application`/`handler`, so this must
# be a plain class statement, not a dynamically built type). It subclasses
# the shared request handler and binds the connection + bundled web root as
# class attributes, exactly as serve() does locally.
class handler(Handler):  # noqa: N801 - name required by Vercel's runtime
    conn = _conn
    web_root = config.WEB_DIR
