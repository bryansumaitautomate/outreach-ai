"""Central configuration and filesystem paths.

All paths are resolved relative to the project root so the app is fully
self-contained within this workspace. The development server binds to
loopback only (see server.py).
"""
from __future__ import annotations

import os
from pathlib import Path

# Project root = parent of the `outreach` package directory.
ROOT = Path(__file__).resolve().parent.parent

WEB_DIR = ROOT / "web"
DATA_DIR = ROOT / "data"
SCHEMA_PATH = Path(__file__).resolve().parent / "schema.sql"
SCHEMA_PG_PATH = Path(__file__).resolve().parent / "schema_pg.sql"

# Default database file. Overridable via env for tests / alternate instances.
DB_PATH = Path(os.environ.get("OUTREACH_DB", DATA_DIR / "outreach.db"))

# Optional PostgreSQL / Supabase backend. When OUTREACH_PG_DSN is set (a
# libpq connection string / URI, e.g. the Supabase *connection pooler* URI
# on port 6543), the app uses Postgres instead of local SQLite — see
# outreach/pg.py. Unset (every local run and the full test suite) keeps the
# default SQLite backend, so psycopg is never imported or required locally.
PG_DSN = os.environ.get("OUTREACH_PG_DSN", "").strip()
USE_PG = bool(PG_DSN)

# Open self-registration. Off by default: a workspace is invite-only once the
# first account exists (only signed-in members add members). When
# OUTREACH_OPEN_SIGNUP is truthy, anyone who can reach the app may create their
# own account from the login screen. The hosted entry (api/index.py) turns
# this on for the shared demo; local runs stay invite-only.
OPEN_SIGNUP = os.environ.get("OUTREACH_OPEN_SIGNUP", "").strip() not in ("", "0", "false", "no")

# Development server binds to loopback only by default — this is a
# local-first tool. A hosted deployment (e.g. Vercel behind its HTTPS
# proxy) sets OUTREACH_PUBLIC=1 to relax the loopback Host restriction and
# switch the CSRF guard to a strict same-origin check (see server.py).
HOST = os.environ.get("OUTREACH_HOST", "127.0.0.1")
PORT = int(os.environ.get("OUTREACH_PORT", "8765"))

# Hosted mode. Off by default: the local tool stays loopback-only.
PUBLIC = os.environ.get("OUTREACH_PUBLIC", "").strip() not in ("", "0", "false", "no")
# Optional explicit Host allowlist for hosted mode (comma-separated, e.g.
# "myapp.vercel.app"). Empty + PUBLIC means "trust the platform proxy's
# Host". Ignored in local (loopback-only) mode.
ALLOWED_HOSTS = {h.strip().lower() for h in
                 os.environ.get("OUTREACH_ALLOWED_HOSTS", "").split(",") if h.strip()}

# --- Real email sending (SMTP) ------------------------------------------
# Off by default: dispatch stays a labeled simulation unless live sending is
# BOTH configured (an SMTP host + a from address) AND explicitly switched on
# (OUTREACH_SEND_LIVE truthy). This preserves the app's "nothing sends by
# accident" invariant; approval-by-default still gates every message.
#   security: starttls (default, port 587) | ssl (port 465) | none
SMTP_HOST = os.environ.get("OUTREACH_SMTP_HOST", "").strip()
SMTP_PORT = int(os.environ.get("OUTREACH_SMTP_PORT", "587") or "587")
SMTP_USER = os.environ.get("OUTREACH_SMTP_USER", "").strip()
SMTP_PASSWORD = os.environ.get("OUTREACH_SMTP_PASSWORD", "")
SMTP_FROM = os.environ.get("OUTREACH_SMTP_FROM", "").strip()
SMTP_FROM_NAME = os.environ.get("OUTREACH_SMTP_FROM_NAME", "").strip()
SMTP_SECURITY = (os.environ.get("OUTREACH_SMTP_SECURITY", "starttls").strip().lower()
                 or "starttls")
SMTP_TIMEOUT = int(os.environ.get("OUTREACH_SMTP_TIMEOUT", "30") or "30")
SEND_LIVE = os.environ.get("OUTREACH_SEND_LIVE", "").strip() not in ("", "0", "false", "no")

# Absolute base URL of this deployment (e.g. https://app.example.com), used to
# build one-click unsubscribe links in sent mail. Set this before live sending
# so recipients receive a working opt-out link.
PUBLIC_URL = os.environ.get("OUTREACH_PUBLIC_URL", "").strip().rstrip("/")

# Secret used to sign unsubscribe tokens (HMAC-SHA256). Set OUTREACH_SECRET_KEY
# in any hosted / multi-instance deployment so links stay valid across restarts
# and across instances. The insecure default is for local use and tests only.
SECRET_KEY = (os.environ.get("OUTREACH_SECRET_KEY", "").strip()
              or "outreach-dev-insecure-key")

# Master key for the at-rest encryption of member mailbox credentials
# (outreach/secrets.py, Fernet). This is the ONLY env secret the per-member
# mailbox feature needs — each member's own password/token is an encrypted
# blob in the DB, never an env var. Set OUTREACH_CRED_KEY to a long random
# string in any real deployment; it falls back to SECRET_KEY for local/dev so
# the feature works out of the box. Rotating it makes existing stored
# credentials undecryptable (members must reconnect their mailbox).
CRED_KEY = (os.environ.get("OUTREACH_CRED_KEY", "").strip() or SECRET_KEY)

# Scheduled-sending worker. It processes due messages for ACTIVE campaigns so
# follow-ups drip automatically. WORKER_TOKEN gates the HTTP trigger endpoint
# (POST /api/worker/run) — the endpoint is DISABLED unless this is set, which
# is how a serverless cron (e.g. Vercel Cron) drives one pass. WORKER_INTERVAL
# is the sleep (seconds) for the standalone loop runner on a persistent host.
WORKER_TOKEN = os.environ.get("OUTREACH_WORKER_TOKEN", "").strip()
WORKER_INTERVAL = int(os.environ.get("OUTREACH_WORKER_INTERVAL", "300") or "300")
# Bulk-sending pacing. WORKER_BATCH caps how many emails ONE sender account
# sends in a single pass, so large campaigns drip across passes instead of
# blasting at once (better deliverability; shorter DB write-lock). SENDER_DAILY_CAP
# is a safety ceiling per sender account per day ACROSS all its campaigns, so a
# Gmail/Workspace account can't be pushed past its provider limit (Gmail ~500,
# Workspace ~2000) and get throttled or suspended. 0 disables a cap.
WORKER_BATCH = int(os.environ.get("OUTREACH_WORKER_BATCH", "25") or "25")
SENDER_DAILY_CAP = int(os.environ.get("OUTREACH_SENDER_DAILY_CAP", "400") or "400")

# Inbound delivery-event webhook (bounces / spam complaints). The PUBLIC
# endpoint stays DISABLED until BOTH are set: a provider this build knows how
# to verify, and its signing secret. Until then no unauthenticated caller can
# push suppression events — see outreach/webhooks.py.
WEBHOOK_PROVIDER = os.environ.get("OUTREACH_WEBHOOK_PROVIDER", "").strip()
WEBHOOK_SECRET = os.environ.get("OUTREACH_WEBHOOK_SECRET", "").strip()

# Inbound mailbox reader (IMAP) for replies and bounce notices. Reading is
# disabled until a host and user are configured; see outreach/inbox.py. This
# is the Sellbird-style path to bounce/reply handling without a provider
# webhook — the mailbox itself is the feedback channel.
IMAP_HOST = os.environ.get("OUTREACH_IMAP_HOST", "").strip()
IMAP_PORT = int(os.environ.get("OUTREACH_IMAP_PORT", "993") or "993")
IMAP_USER = os.environ.get("OUTREACH_IMAP_USER", "").strip()
IMAP_PASSWORD = os.environ.get("OUTREACH_IMAP_PASSWORD", "")
IMAP_MAILBOX = os.environ.get("OUTREACH_IMAP_MAILBOX", "INBOX").strip() or "INBOX"
IMAP_SECURITY = os.environ.get("OUTREACH_IMAP_SECURITY", "ssl").strip() or "ssl"

# AI drafting (Anthropic). Bring-your-own-key: each member stores THEIR OWN
# API key (encrypted, per member) under My Mailbox -> AI drafting. There is no
# deployment API key or on/off env flag; a member has AI drafting exactly when
# they have saved a key. See outreach/drafter.py. The settings below are only
# operational defaults for the request, not secrets.
AI_MODEL = os.environ.get("OUTREACH_AI_MODEL", "").strip() or "claude-sonnet-5-6"
AI_MAX_TOKENS = int(os.environ.get("OUTREACH_AI_MAX_TOKENS", "2048") or "2048")
AI_TIMEOUT = int(os.environ.get("OUTREACH_AI_TIMEOUT", "30") or "30")

# Safety defaults applied to new campaigns. These are enforced by the
# scheduler simulation; no messages are ever actually sent by this app.
DEFAULTS = {
    "daily_limit": 50,
    "quiet_start": "20:00",  # wall-clock in the campaign's zone; no sends at/after
    "quiet_end": "08:00",    # ...and before this hour (same zone)
    "timezone": "UTC",       # IANA zone for quiet hours + schedule resolution
    "approval_required": True,  # approval-by-default
}


def ensure_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
