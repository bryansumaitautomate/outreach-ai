"""Schema migrations for existing local databases.

The schema.sql script uses CREATE TABLE IF NOT EXISTS, which keeps fresh
databases correct but does not alter tables that already exist from an
older build. This module closes that gap:

* Each migration is a small function keyed by a sequential version number.
* The applied version is stored in ``PRAGMA user_version`` (a SQLite
  builtin), so it survives reopen and costs no extra table.
* The runner applies only the migrations newer than the stored version,
  inside one transaction each, then records the new version. Running it
  again on an up-to-date database is a no-op — idempotent by design.
* Migrations must be additive (ALTER TABLE ADD COLUMN, new indexes, new
  tables) and must never delete or rewrite user data.

Add future migrations by appending a new entry to MIGRATIONS; never edit
an applied one.
"""
from __future__ import annotations

import sqlite3


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _m1_messages_token_notes(conn: sqlite3.Connection) -> None:
    """v0.1 pre-migration databases: messages lacked token_notes."""
    if "token_notes" not in _table_columns(conn, "messages"):
        conn.execute(
            "ALTER TABLE messages ADD COLUMN token_notes TEXT NOT NULL DEFAULT '{}'")
    # Backfill any rows created before the column existed (DEFAULT '{}' covers
    # them already, but make the guarantee explicit).
    conn.execute(
        "UPDATE messages SET token_notes='{}' WHERE token_notes IS NULL")


def _m2_messages_approved_at(conn: sqlite3.Connection) -> None:
    """Approval-evidence column. Additive and non-destructive; NO backfill.

    Adds messages.approved_at if missing. Every legacy row — approved,
    scheduled, or otherwise — deliberately gets NO evidence: backfilling a
    timestamp would fabricate approval for content that may have changed
    since. The scheduler therefore holds all evidence-less rows
    (fail-closed) until a human re-approves them in the review UI, which
    grants evidence explicitly. Content is never deleted or altered.
    """
    if "approved_at" not in _table_columns(conn, "messages"):
        conn.execute("ALTER TABLE messages ADD COLUMN approved_at TEXT")


def _m3_messages_revision_and_recipient(conn: sqlite3.Connection) -> None:
    """Review-binding columns. Additive and non-destructive; NO backfill.

    * messages.revision (default 1): collision-safe content counter that
      edits increment; approvals bind to the revision the reviewer saw.
    * messages.approved_recipient: the exact contact email an approval
      covers; dispatch fails closed if the contact's email changes after.

    Legacy rows get revision=1 and no evidence — consistent with v2's
    fail-closed rule: they are held until a human re-reviews them.
    """
    cols = _table_columns(conn, "messages")
    if "revision" not in cols:
        conn.execute(
            "ALTER TABLE messages ADD COLUMN revision INTEGER NOT NULL DEFAULT 1")
    if "approved_recipient" not in cols:
        conn.execute("ALTER TABLE messages ADD COLUMN approved_recipient TEXT")


def _m4_operator_tables(conn: sqlite3.Connection) -> None:
    """Operator/account tables: saved sending domains, member accounts,
    sessions. Additive only; no user data is touched. Deliberately NOT part
    of seed.USER_DATA_TABLES: registering a member or saving a domain must
    not block loading the synthetic demo data (or vice versa)."""
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS sending_domains (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            domain      TEXT NOT NULL UNIQUE,
            role        TEXT NOT NULL DEFAULT 'sending',
            notes       TEXT,
            created_at  TEXT NOT NULL DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS users (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            email           TEXT NOT NULL UNIQUE,
            display_name    TEXT,
            password_hash   TEXT NOT NULL,
            failed_attempts INTEGER NOT NULL DEFAULT 0,
            locked_until    TEXT,
            created_at      TEXT NOT NULL DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS sessions (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            token_hash  TEXT NOT NULL UNIQUE,
            user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            created_at  TEXT NOT NULL DEFAULT (datetime('now')),
            expires_at  TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);
    """)


def _m5_campaigns_timezone(conn: sqlite3.Connection) -> None:
    """Explicit scheduling zone per campaign. Additive and non-destructive.

    Adds campaigns.timezone with DEFAULT 'UTC'. Existing campaigns become
    explicitly UTC — a concrete, DST-free zone rather than the old
    implicit "naive local wall-clock" convention. No scheduled_at value is
    rewritten: the app never guesses a zone for a time written under the
    old convention, so any legacy naive schedule is held fail-closed by
    the scheduler until a human re-schedules it. See timezones.py.
    """
    if "timezone" not in _table_columns(conn, "campaigns"):
        conn.execute(
            "ALTER TABLE campaigns ADD COLUMN timezone TEXT NOT NULL "
            "DEFAULT 'UTC'")


def _m6_events_actor(conn: sqlite3.Connection) -> None:
    """Attribute activity to the member who caused it. Additive.

    Adds events.actor (the acting member's email, NULL for pre-membership
    rows and for system actions with no signed-in member). Existing events
    keep actor NULL — the app never back-attributes an action it did not
    witness. See models.set_actor / current_actor for how the acting
    member is threaded per request.
    """
    if "actor" not in _table_columns(conn, "events"):
        conn.execute("ALTER TABLE events ADD COLUMN actor TEXT")


def _m7_inbound_events(conn: sqlite3.Connection) -> None:
    """Processed-mailbox-event ledger (replies & bounces read over IMAP).
    Additive. The UNIQUE uid is what makes reprocessing the same email a
    no-op; no user data is touched."""
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS inbound_events (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            uid                 TEXT NOT NULL UNIQUE,
            kind                TEXT NOT NULL,
            recipient           TEXT,
            matched_message_id  INTEGER REFERENCES messages(id) ON DELETE SET NULL,
            action              TEXT,
            detail              TEXT,
            created_at          TEXT NOT NULL DEFAULT (datetime('now'))
        );
    """)


def _m8_mailboxes_and_secrets(conn: sqlite3.Connection) -> None:
    """Per-member sending identities (seam S6, Sellbird-style) plus an
    encrypted secret store. Additive. Credentials NEVER live in `mailboxes`:
    the row keeps only metadata and a `secret_ref` pointing at a `secrets`
    row, whose ciphertext is written by outreach/secrets.py. Mailboxes are
    owner-scoped by member email."""
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS secrets (
            ref         TEXT PRIMARY KEY,
            ciphertext  TEXT NOT NULL,
            created_at  TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at  TEXT NOT NULL DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS mailboxes (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            owner_email      TEXT NOT NULL,
            provider         TEXT NOT NULL DEFAULT 'smtp',
            label            TEXT,
            from_email       TEXT NOT NULL,
            from_name        TEXT,
            smtp_host        TEXT NOT NULL,
            smtp_port        INTEGER NOT NULL DEFAULT 587,
            smtp_security    TEXT NOT NULL DEFAULT 'starttls',
            smtp_user        TEXT NOT NULL,
            imap_host        TEXT,
            imap_port        INTEGER NOT NULL DEFAULT 993,
            imap_security    TEXT NOT NULL DEFAULT 'ssl',
            imap_user        TEXT,
            imap_mailbox     TEXT NOT NULL DEFAULT 'INBOX',
            secret_ref       TEXT NOT NULL,
            status           TEXT NOT NULL DEFAULT 'active',
            smtp_verified_at TEXT,
            imap_verified_at TEXT,
            created_at       TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at       TEXT NOT NULL DEFAULT (datetime('now'))
        );
        CREATE INDEX IF NOT EXISTS idx_mailboxes_owner ON mailboxes(owner_email);
    """)


def _m10_company_contact_owner(conn: sqlite3.Connection) -> None:
    """Per-member isolation: give companies and contacts an owner (campaigns
    got one in m9). Additive; existing rows get NULL and are backfilled to the
    legacy owner by db.backfill_owners(). Reads are scoped to the acting member
    in models.py. SQLite keeps its global UNIQUE here (effectively single-user
    locally); Postgres relaxes it to per-owner — see schema_pg.sql."""
    if "owner_email" not in _table_columns(conn, "companies"):
        conn.execute("ALTER TABLE companies ADD COLUMN owner_email TEXT")
    if "owner_email" not in _table_columns(conn, "contacts"):
        conn.execute("ALTER TABLE contacts ADD COLUMN owner_email TEXT")


def _m9_campaigns_owner(conn: sqlite3.Connection) -> None:
    """Record which member owns each campaign. The scheduled worker uses this
    to send a campaign's due messages from that member's verified mailbox.
    Additive; existing campaigns get NULL (owner-less) and are only sent by
    the env mailbox fallback or manual Send-live by a member with a mailbox."""
    if "owner_email" not in _table_columns(conn, "campaigns"):
        conn.execute("ALTER TABLE campaigns ADD COLUMN owner_email TEXT")


# Ordered list: (version, name, callable). Append-only.
def _m11_ai_keys_provider(conn: sqlite3.Connection) -> None:
    """Per-member AI keys gained a provider column (Anthropic / OpenRouter /
    any OpenAI-compatible endpoint). Ensure the table and column exist."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS ai_keys ("
        "owner_email TEXT PRIMARY KEY, secret_ref TEXT NOT NULL, "
        "provider TEXT, model TEXT, hint TEXT, "
        "created_at TEXT NOT NULL DEFAULT (datetime('now')), "
        "updated_at TEXT NOT NULL DEFAULT (datetime('now')))")
    if "provider" not in _table_columns(conn, "ai_keys"):
        conn.execute("ALTER TABLE ai_keys ADD COLUMN provider TEXT")


def _m12_enrich_keys(conn: sqlite3.Connection) -> None:
    """Per-member people-enrichment provider key (bring-your-own-key, e.g.
    Hunter.io). Plaintext lives only in `secrets`; this table keeps a ref,
    the provider and a last-4 hint. Additive; one row per member."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS enrich_keys ("
        "owner_email TEXT PRIMARY KEY, secret_ref TEXT NOT NULL, "
        "provider TEXT, hint TEXT, "
        "created_at TEXT NOT NULL DEFAULT (datetime('now')), "
        "updated_at TEXT NOT NULL DEFAULT (datetime('now')))")


def _m13_contact_lists(conn: sqlite3.Connection) -> None:
    """Contact lists / folders: a named grouping of contacts (owner-scoped) and
    its membership table, so a campaign can target one folder. Additive."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS contact_lists ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, "
        "owner_email TEXT, "
        "created_at TEXT NOT NULL DEFAULT (datetime('now')))")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS contact_list_members ("
        "list_id INTEGER NOT NULL REFERENCES contact_lists(id) ON DELETE CASCADE, "
        "contact_id INTEGER NOT NULL REFERENCES contacts(id) ON DELETE CASCADE, "
        "PRIMARY KEY (list_id, contact_id))")


def _m14_workspaces(conn: sqlite3.Connection) -> None:
    """Supabase-style workspaces. Each user owns a workspace keyed by their own
    email — the SAME owner_email already stamped on every data row — so no data
    re-scoping is needed. workspace_members maps a workspace (its owner's email)
    to the users allowed to act in it; users.active_workspace remembers the
    currently-selected workspace (NULL = the member's own). Additive."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS workspace_members ("
        "workspace_owner TEXT NOT NULL, member_email TEXT NOT NULL, "
        "role TEXT NOT NULL DEFAULT 'member', "
        "created_at TEXT NOT NULL DEFAULT (datetime('now')), "
        "PRIMARY KEY (workspace_owner, member_email))")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_wsm_member "
                 "ON workspace_members(member_email)")
    if "active_workspace" not in _table_columns(conn, "users"):
        conn.execute("ALTER TABLE users ADD COLUMN active_workspace TEXT")


def _m15_domain_verification(conn: sqlite3.Connection) -> None:
    """Sending-domain verification + per-workspace ownership: remember which
    workspace owns a domain, its DKIM selector, and when its DNS records were
    last checked / verified. Additive."""
    cols = _table_columns(conn, "sending_domains")
    if "owner_email" not in cols:
        conn.execute("ALTER TABLE sending_domains ADD COLUMN owner_email TEXT")
    if "dkim_selector" not in cols:
        conn.execute("ALTER TABLE sending_domains ADD COLUMN dkim_selector TEXT")
    if "verified_at" not in cols:
        conn.execute("ALTER TABLE sending_domains ADD COLUMN verified_at TEXT")
    if "last_checked_at" not in cols:
        conn.execute("ALTER TABLE sending_domains ADD COLUMN last_checked_at TEXT")


def _m16_domain_provider(conn: sqlite3.Connection) -> None:
    """Connect a sending domain to an email provider (Resend/Postmark/…): store
    the provider, an encrypted-secret ref, the provider's remote id/status, the
    DNS records it requires, region, return-path domain, and a default From
    identity for provider-based sends. Additive."""
    cols = _table_columns(conn, "sending_domains")
    for col in ("provider", "provider_secret_ref", "provider_remote_id",
                "provider_status", "provider_records", "provider_region",
                "return_path_domain", "from_email", "from_name"):
        if col not in cols:
            conn.execute(f"ALTER TABLE sending_domains ADD COLUMN {col} TEXT")


def _m17_scoped_suppressions_meetings(conn: sqlite3.Connection) -> None:
    """Per-member isolation for the do-not-email list and meetings, which every
    member could see. suppressions is rebuilt because its uniqueness moves from
    global to per owner; existing rows keep a NULL owner, which still applies to
    every workspace, so nobody becomes emailable by this change."""
    if "owner_email" not in _table_columns(conn, "suppressions"):
        conn.execute(
            "CREATE TABLE suppressions_new ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT, domain TEXT, "
            "reason TEXT NOT NULL DEFAULT 'manual', note TEXT, "
            "created_at TEXT NOT NULL DEFAULT (datetime('now')), owner_email TEXT)")
        conn.execute("INSERT INTO suppressions_new (id,email,domain,reason,note,created_at) "
                     "SELECT id,email,domain,reason,note,created_at FROM suppressions")
        conn.execute("DROP TABLE suppressions")
        conn.execute("ALTER TABLE suppressions_new RENAME TO suppressions")
    for col in ("email", "domain"):
        conn.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS suppressions_owner_{col} "
                     f"ON suppressions(IFNULL(owner_email,''), {col})")
    if "owner_email" not in _table_columns(conn, "meetings"):
        conn.execute("ALTER TABLE meetings ADD COLUMN owner_email TEXT")
    conn.execute(
        "UPDATE meetings SET owner_email=COALESCE("
        "(SELECT owner_email FROM contacts WHERE id=meetings.contact_id),"
        "(SELECT owner_email FROM companies WHERE id=meetings.company_id)) "
        "WHERE owner_email IS NULL")


def _m18_nova_turns(conn: sqlite3.Connection) -> None:
    """Chat turns are claimed on the thread before anything runs. The turn and
    proposal tables are new, so schema.sql creates them. Additive."""
    cols = _table_columns(conn, "nova_threads")
    if "revision" not in cols:
        conn.execute("ALTER TABLE nova_threads ADD COLUMN revision INTEGER NOT NULL DEFAULT 0")
    if "turn_id" not in cols:
        conn.execute("ALTER TABLE nova_threads ADD COLUMN turn_id INTEGER")


def _m19_send_failures(conn: sqlite3.Connection) -> None:
    """Record why a send failed so members can see it."""
    cols = _table_columns(conn, "messages")
    if "send_error" not in cols:
        conn.execute("ALTER TABLE messages ADD COLUMN send_error TEXT")
    if "send_attempts" not in cols:
        conn.execute("ALTER TABLE messages ADD COLUMN send_attempts INTEGER NOT NULL DEFAULT 0")
    if "send_problem" not in _table_columns(conn, "campaigns"):
        conn.execute("ALTER TABLE campaigns ADD COLUMN send_problem TEXT")


def _m20_company_pin(conn: sqlite3.Connection) -> None:
    """Map pin for a company's location."""
    cols = _table_columns(conn, "companies")
    for name in ("lat", "lon"):
        if name not in cols:
            conn.execute(f"ALTER TABLE companies ADD COLUMN {name} REAL")


def _m21_events_entity_index(conn: sqlite3.Connection) -> None:
    """History looks events up by the record they belong to."""
    conn.execute("CREATE INDEX IF NOT EXISTS idx_events_entity ON events(entity)")


def _m22_followup_approvals(conn: sqlite3.Connection) -> None:
    """Follow-ups approved together with the first email."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS followup_approvals ("
        "campaign_id INTEGER NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE, "
        "contact_id INTEGER NOT NULL REFERENCES contacts(id) ON DELETE CASCADE, "
        "step_number INTEGER NOT NULL, recipient TEXT NOT NULL, "
        "text_hash TEXT NOT NULL, approved_at TEXT NOT NULL, "
        "PRIMARY KEY (campaign_id, contact_id, step_number))")


def _m23_campaign_removed(conn: sqlite3.Connection) -> None:
    """People taken out of one campaign without deleting the contact."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS campaign_removed ("
        "campaign_id INTEGER NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE, "
        "contact_id INTEGER NOT NULL REFERENCES contacts(id) ON DELETE CASCADE, "
        "stopped TEXT NOT NULL DEFAULT '[]', removed_at TEXT NOT NULL, "
        "PRIMARY KEY (campaign_id, contact_id))")


def _m24_campaign_people_and_custom(conn: sqlite3.Connection) -> None:
    """People added straight to a campaign, custom contact variables, and the
    flag that keeps a campaign's audience to its own people."""
    if "custom" not in _table_columns(conn, "contacts"):
        conn.execute(
            "ALTER TABLE contacts ADD COLUMN custom TEXT NOT NULL DEFAULT '{}'")
    if "own_people" not in _table_columns(conn, "campaigns"):
        conn.execute(
            "ALTER TABLE campaigns ADD COLUMN own_people INTEGER NOT NULL DEFAULT 0")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS campaign_people ("
        "campaign_id INTEGER NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE, "
        "contact_id INTEGER NOT NULL REFERENCES contacts(id) ON DELETE CASCADE, "
        "added_at TEXT NOT NULL, PRIMARY KEY (campaign_id, contact_id))")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_campaign_people_contact "
        "ON campaign_people(contact_id)")


def _m25_replies(conn: sqlite3.Connection) -> None:
    """Receiving replies through Resend (reply domains) and storing them,
    plus IMAP reply-check status. Additive; nothing existing is rewritten."""
    cols = _table_columns(conn, "sending_domains")
    for col in ("reply_domain", "reply_remote_id", "reply_status",
                "reply_records", "reply_forward_to", "reply_checked_at",
                "reply_error"):
        if col not in cols:
            conn.execute(f"ALTER TABLE sending_domains ADD COLUMN {col} TEXT")
    mcols = _table_columns(conn, "mailboxes")
    if "check_error" not in mcols:
        conn.execute("ALTER TABLE mailboxes ADD COLUMN check_error TEXT")
    if "checked_at" not in mcols:
        conn.execute("ALTER TABLE mailboxes ADD COLUMN checked_at TEXT")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS replies ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "owner_email TEXT, "
        "uid TEXT NOT NULL UNIQUE, "
        "message_id INTEGER REFERENCES messages(id) ON DELETE SET NULL, "
        "campaign_id INTEGER REFERENCES campaigns(id) ON DELETE SET NULL, "
        "contact_id INTEGER REFERENCES contacts(id) ON DELETE CASCADE, "
        "kind TEXT NOT NULL, "
        "from_email TEXT, "
        "from_name TEXT, "
        "reply_to TEXT, "
        "subject TEXT, "
        "body TEXT, "
        "attachments TEXT NOT NULL DEFAULT '[]', "
        "received_at TEXT, "
        "read_at TEXT, "
        "forward_to TEXT, "
        "forwarded_at TEXT, "
        "forward_attempts INTEGER NOT NULL DEFAULT 0, "
        "forward_error TEXT, "
        "created_at TEXT NOT NULL DEFAULT (datetime('now')))")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_replies_owner_received "
        "ON replies(owner_email, received_at)")


MIGRATIONS = [
    (1, "messages.token_notes", _m1_messages_token_notes),
    (2, "messages.approved_at", _m2_messages_approved_at),
    (3, "messages.revision_and_recipient", _m3_messages_revision_and_recipient),
    (4, "operator_tables", _m4_operator_tables),
    (5, "campaigns.timezone", _m5_campaigns_timezone),
    (6, "events.actor", _m6_events_actor),
    (7, "inbound_events", _m7_inbound_events),
    (8, "mailboxes_and_secrets", _m8_mailboxes_and_secrets),
    (9, "campaigns.owner_email", _m9_campaigns_owner),
    (10, "company_contact.owner_email", _m10_company_contact_owner),
    (11, "ai_keys.provider", _m11_ai_keys_provider),
    (12, "enrich_keys", _m12_enrich_keys),
    (13, "contact_lists", _m13_contact_lists),
    (14, "workspaces", _m14_workspaces),
    (15, "domain_verification", _m15_domain_verification),
    (16, "domain_provider", _m16_domain_provider),
    (17, "scoped_suppressions_meetings", _m17_scoped_suppressions_meetings),
    (18, "nova_turns", _m18_nova_turns),
    (19, "send_failures", _m19_send_failures),
    (20, "company_pin", _m20_company_pin),
    (21, "events.entity_index", _m21_events_entity_index),
    (22, "followup_approvals", _m22_followup_approvals),
    (23, "campaign_removed", _m23_campaign_removed),
    (24, "campaign_people_and_custom", _m24_campaign_people_and_custom),
    (25, "replies", _m25_replies),
]


def current_version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def migrate(conn: sqlite3.Connection) -> list[str]:
    """Apply pending migrations in order. Returns names of applied steps."""
    applied: list[str] = []
    version = current_version(conn)
    for ver, name, fn in MIGRATIONS:
        if ver <= version:
            continue
        # Idempotence guard even if user_version was lost or hand-edited:
        # each migration re-checks its own precondition before acting.
        fn(conn)
        conn.execute(f"PRAGMA user_version = {int(ver)}")
        conn.commit()
        applied.append(name)
    return applied
