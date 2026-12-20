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

# Default database file. Overridable via env for tests / alternate instances.
DB_PATH = Path(os.environ.get("OUTREACH_DB", DATA_DIR / "outreach.db"))

# Development server binds to loopback only. Not configurable to a public
# interface by design — this is a local-first tool.
HOST = "127.0.0.1"
PORT = int(os.environ.get("OUTREACH_PORT", "8765"))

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
