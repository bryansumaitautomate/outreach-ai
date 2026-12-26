-- Outreach database schema (SQLite).
-- Clean-room design; no third-party schema was copied.

PRAGMA foreign_keys = ON;

-- Companies: prospecting targets. `signals` holds a JSON array of buying
-- signals (synthetic in the current slice; see docs/ROADMAP.md).
CREATE TABLE IF NOT EXISTS companies (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL,
    domain      TEXT,
    industry    TEXT,
    size        TEXT,                 -- e.g. "11-50", "201-500"
    location    TEXT,
    website     TEXT,
    lat         REAL,                 -- map pin for location, if one is set
    lon         REAL,
    signals     TEXT NOT NULL DEFAULT '[]',   -- JSON array of strings
    notes       TEXT,
    -- Member who owns this row. Reads are scoped to the acting member; a
    -- NULL owner is legacy/shared (production backfills NULLs to an owner).
    owner_email TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(name, domain)
);

-- Contacts belong to a company.
-- email_status: unverified | valid | risky | invalid  (see verify.py).
CREATE TABLE IF NOT EXISTS contacts (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id    INTEGER REFERENCES companies(id) ON DELETE CASCADE,
    first_name    TEXT NOT NULL,
    last_name     TEXT,
    title         TEXT,
    email         TEXT,
    email_status  TEXT NOT NULL DEFAULT 'unverified',
    phone         TEXT,
    linkedin      TEXT,
    location      TEXT,
    custom        TEXT NOT NULL DEFAULT '{}',   -- JSON object: variable name -> text
    owner_email   TEXT,   -- owning member; reads scoped to the acting member
    created_at    TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(email)
);

-- Campaigns group a sequence of steps and carry safety settings.
-- status: draft | active | paused
CREATE TABLE IF NOT EXISTS campaigns (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    name              TEXT NOT NULL,
    status            TEXT NOT NULL DEFAULT 'draft',
    from_name         TEXT,
    from_email        TEXT,
    daily_limit       INTEGER NOT NULL DEFAULT 50,
    quiet_start       TEXT NOT NULL DEFAULT '20:00',
    quiet_end         TEXT NOT NULL DEFAULT '08:00',
    -- IANA zone name (e.g. 'America/New_York'). Quiet hours are evaluated
    -- in this zone and schedules are resolved from it to an absolute UTC
    -- instant (with a defined DST gap/fold policy; see timezones.py).
    timezone          TEXT NOT NULL DEFAULT 'UTC',
    approval_required INTEGER NOT NULL DEFAULT 1,
    -- Email of the member who owns this campaign; the scheduled worker sends
    -- its due messages from this member's verified mailbox.
    owner_email       TEXT,
    -- Why the worker could not send for this campaign at all, if it couldn't.
    send_problem      TEXT,
    -- 1 once anyone was added to this campaign directly; never reset.
    own_people        INTEGER NOT NULL DEFAULT 0,
    created_at        TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Ordered steps within a campaign. Templates use {{token}} placeholders.
CREATE TABLE IF NOT EXISTS sequence_steps (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign_id INTEGER NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
    step_number INTEGER NOT NULL,
    wait_days   INTEGER NOT NULL DEFAULT 0,   -- days to wait after prior step
    subject     TEXT NOT NULL DEFAULT '',
    body        TEXT NOT NULL DEFAULT '',
    UNIQUE(campaign_id, step_number)
);

-- Messages are the rendered, per-contact outbound drafts.
-- status lifecycle:
--   draft -> pending_approval -> approved -> scheduled -> sent
--   (branches: skipped, bounced, replied)
-- Approval-by-default: messages start in pending_approval and cannot be
-- scheduled/sent until explicitly approved.
-- token_notes: JSON {missing: [...], unknown: [...]} captured at render time
--   so the review queue can flag drafts that used fallback text.
-- approved_at: timestamp set when a human approved the draft. Dispatch
--   eligibility requires this evidence; 'scheduled' rows without it
--   (legacy or tampered) are conservatively held.
-- approved_recipient: the exact contact email the reviewer approved for.
--   Dispatch fails closed if the contact's current email differs.
-- revision: collision-safe content counter, incremented by every edit.
--   Approvals bind to the revision AND recipient the reviewer saw; stale
--   reviews are refused so nobody approves unseen content or recipients.
CREATE TABLE IF NOT EXISTS messages (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign_id   INTEGER NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
    contact_id    INTEGER NOT NULL REFERENCES contacts(id) ON DELETE CASCADE,
    step_number   INTEGER NOT NULL DEFAULT 1,
    subject       TEXT NOT NULL DEFAULT '',
    body          TEXT NOT NULL DEFAULT '',
    token_notes   TEXT NOT NULL DEFAULT '{}',
    status        TEXT NOT NULL DEFAULT 'pending_approval',
    approved_at   TEXT,
    approved_recipient TEXT,
    revision      INTEGER NOT NULL DEFAULT 1,
    scheduled_at  TEXT,
    sent_at       TEXT,
    -- Why the last send attempt failed, in words for the member.
    send_error    TEXT,
    send_attempts INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at    TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Suppression list. A match on email OR domain blocks all sends.
-- reason: opt_out | bounce | manual | complaint
CREATE TABLE IF NOT EXISTS suppressions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    email       TEXT,
    domain      TEXT,
    reason      TEXT NOT NULL DEFAULT 'manual',
    note        TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    owner_email TEXT    -- NULL = applies to every workspace (opt-outs, bounces)
);

-- Inbound mailbox events already processed (replies & bounce notices read
-- over IMAP). The UNIQUE uid makes reprocessing the same email a no-op.
-- kind: reply | bounce | ambiguous    action: replied_stopped | suppressed | review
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

-- Meetings booked from outreach (used by the dashboard).
-- status: scheduled | completed | no_show | canceled
CREATE TABLE IF NOT EXISTS meetings (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    contact_id  INTEGER REFERENCES contacts(id) ON DELETE SET NULL,
    company_id  INTEGER REFERENCES companies(id) ON DELETE SET NULL,
    title       TEXT,
    scheduled_at TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'scheduled',
    notes       TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    owner_email TEXT
);

-- Append-only activity/event log. Powers funnel metrics & recent activity.
-- type examples: contact_added, message_approved, message_sent,
--   message_replied, message_bounced, opt_out, meeting_booked
CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    type        TEXT NOT NULL,
    entity      TEXT,              -- "contact:42", "message:7", etc.
    summary     TEXT,
    meta        TEXT NOT NULL DEFAULT '{}',   -- JSON
    actor       TEXT,              -- acting member's email; NULL for system
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Sending/email domains the operator says they use. role: 'email' | 'sending'.
-- No verification is performed in this build: verified_at stays NULL and the
-- UI says so. Kept for guidance + campaign sanity checks later.
CREATE TABLE IF NOT EXISTS sending_domains (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    domain      TEXT NOT NULL UNIQUE,
    role        TEXT NOT NULL DEFAULT 'sending',
    notes       TEXT,
    owner_email TEXT,
    dkim_selector TEXT,
    verified_at TEXT,
    last_checked_at TEXT,
    provider TEXT,
    provider_secret_ref TEXT,
    provider_remote_id TEXT,
    provider_status TEXT,
    provider_records TEXT,
    provider_region TEXT,
    return_path_domain TEXT,
    from_email TEXT,
    from_name TEXT,
    -- Receiving replies through Resend (reply.<domain>). NULL=off.
    reply_domain TEXT,
    reply_remote_id TEXT,
    reply_status TEXT,
    reply_records TEXT,
    reply_forward_to TEXT,
    reply_checked_at TEXT,
    reply_error TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Membership accounts. Passwords are scrypt-hashed (salt + parameters
-- encoded in password_hash); plaintext is never stored. failed_attempts /
-- locked_until implement a simple login-throttle.
CREATE TABLE IF NOT EXISTS users (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    email           TEXT NOT NULL UNIQUE,
    display_name    TEXT,
    password_hash   TEXT NOT NULL,
    failed_attempts INTEGER NOT NULL DEFAULT 0,
    locked_until    TEXT,
    active_workspace TEXT,
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Workspaces (Supabase-style): a workspace is keyed by its owner's email (the
-- same owner_email stamped on every data row). This table lists the users
-- allowed to act in a workspace they do not own. An owner implicitly has
-- access to their own workspace without a row here.
CREATE TABLE IF NOT EXISTS workspace_members (
    workspace_owner TEXT NOT NULL,
    member_email    TEXT NOT NULL,
    role            TEXT NOT NULL DEFAULT 'member',
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (workspace_owner, member_email)
);
CREATE INDEX IF NOT EXISTS idx_wsm_member ON workspace_members(member_email);

-- Sessions: the bearer token lives only in an HttpOnly cookie; the DB
-- stores its SHA-256 so a DB leak cannot be replayed as logins.
CREATE TABLE IF NOT EXISTS sessions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    token_hash  TEXT NOT NULL UNIQUE,
    user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    expires_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_contacts_company ON contacts(company_id);
CREATE INDEX IF NOT EXISTS idx_messages_status ON messages(status);
CREATE INDEX IF NOT EXISTS idx_messages_campaign ON messages(campaign_id);
CREATE INDEX IF NOT EXISTS idx_messages_contact ON messages(contact_id);
CREATE INDEX IF NOT EXISTS idx_events_created ON events(created_at);
CREATE INDEX IF NOT EXISTS idx_events_type ON events(type);
CREATE INDEX IF NOT EXISTS idx_events_entity ON events(entity);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);

-- Encrypted secret store: credential ciphertext written by outreach/secrets.py
-- (Fernet, key from OUTREACH_CRED_KEY). Plaintext is never stored here.
CREATE TABLE IF NOT EXISTS secrets (
    ref         TEXT PRIMARY KEY,
    ciphertext  TEXT NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Per-member AI drafting key (bring-your-own-key). The plaintext API key lives
-- only in `secrets` (encrypted); this row keeps a reference, the chosen model,
-- and a last-4 hint for display. One row per member (owner_email).
CREATE TABLE IF NOT EXISTS ai_keys (
    owner_email TEXT PRIMARY KEY,
    secret_ref  TEXT NOT NULL,
    provider    TEXT,
    model       TEXT,
    hint        TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Contact lists / folders: a named grouping of contacts, owner-scoped, so a
-- campaign can target "this folder" instead of everyone.
CREATE TABLE IF NOT EXISTS contact_lists (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL,
    owner_email TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS contact_list_members (
    list_id    INTEGER NOT NULL REFERENCES contact_lists(id) ON DELETE CASCADE,
    contact_id INTEGER NOT NULL REFERENCES contacts(id) ON DELETE CASCADE,
    PRIMARY KEY (list_id, contact_id)
);

-- Per-member people-enrichment provider key (bring-your-own-key: Hunter.io
-- etc.). Plaintext lives only in `secrets` (encrypted); this row keeps a
-- reference, the provider, and a last-4 hint. One row per member.
CREATE TABLE IF NOT EXISTS enrich_keys (
    owner_email TEXT PRIMARY KEY,
    secret_ref  TEXT NOT NULL,
    provider    TEXT,
    hint        TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Per-member sending identities. Credentials are NOT stored here — only
-- metadata and a secret_ref into `secrets`. Owner-scoped by member email.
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
    check_error      TEXT,
    checked_at       TEXT,
    created_at       TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at       TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_mailboxes_owner ON mailboxes(owner_email);

-- Replies read by polling Resend's receiving API or a member's IMAP mailbox.
-- The uid is the same ledger uid recorded in inbound_events, so deleting a
-- row here never causes the same email to be imported again.
CREATE TABLE IF NOT EXISTS replies (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_email      TEXT,
    uid              TEXT NOT NULL UNIQUE,
    message_id       INTEGER REFERENCES messages(id) ON DELETE SET NULL,
    campaign_id      INTEGER REFERENCES campaigns(id) ON DELETE SET NULL,
    contact_id       INTEGER REFERENCES contacts(id) ON DELETE CASCADE,
    kind             TEXT NOT NULL,
    from_email       TEXT,
    from_name        TEXT,
    reply_to         TEXT,
    subject          TEXT,
    body             TEXT,
    attachments      TEXT NOT NULL DEFAULT '[]',
    received_at      TEXT,
    read_at          TEXT,
    forward_to       TEXT,
    forwarded_at     TEXT,
    forward_attempts INTEGER NOT NULL DEFAULT 0,
    forward_error    TEXT,
    created_at       TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_replies_owner_received
    ON replies(owner_email, received_at);

CREATE TABLE IF NOT EXISTS nova_threads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    workspace TEXT NOT NULL REFERENCES users(email) ON DELETE CASCADE,
    title TEXT NOT NULL,
    messages TEXT NOT NULL,
    updated TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 0,
    turn_id INTEGER
);
CREATE INDEX IF NOT EXISTS nova_recent ON nova_threads(user_id, workspace, updated);

-- One row per chat request. The request id makes a retry return the first
-- outcome instead of acting twice; beat is a lease (epoch seconds) that lets a
-- request cut off by the host be recovered.
CREATE TABLE IF NOT EXISTS nova_turns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    workspace TEXT NOT NULL REFERENCES users(email) ON DELETE CASCADE,
    request_id TEXT NOT NULL,
    thread_id INTEGER,
    status TEXT NOT NULL,
    text TEXT NOT NULL,
    outcomes TEXT NOT NULL,
    error TEXT,
    beat INTEGER NOT NULL,
    UNIQUE(user_id, workspace, request_id)
);

-- Decisions Nova may only carry out after the member approves the exact scope.
CREATE TABLE IF NOT EXISTS nova_proposals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    workspace TEXT NOT NULL REFERENCES users(email) ON DELETE CASCADE,
    thread_id INTEGER NOT NULL REFERENCES nova_threads(id) ON DELETE CASCADE,
    target TEXT NOT NULL,
    action TEXT NOT NULL,
    detail TEXT NOT NULL,
    status TEXT NOT NULL,
    expires INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS nova_proposals_thread ON nova_proposals(thread_id);

CREATE TABLE IF NOT EXISTS nova_memory (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    workspace TEXT NOT NULL REFERENCES users(email) ON DELETE CASCADE,
    notes TEXT NOT NULL,
    revision INTEGER NOT NULL,
    UNIQUE(user_id, workspace)
);


CREATE TABLE IF NOT EXISTS ai_profiles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_email TEXT NOT NULL,
    secret_ref TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    hint TEXT,
    UNIQUE(owner_email, secret_ref)
);
CREATE TABLE IF NOT EXISTS ai_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_email TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    requests BIGINT NOT NULL,
    tokens BIGINT NOT NULL,
    unreported BIGINT NOT NULL,
    UNIQUE(owner_email, provider, model)
);

-- Follow-ups approved ahead of time, together with the email before them. Bound
-- to one person, one address and the hash of the exact text shown. When the
-- step comes due it is sent only if all three still match.
CREATE TABLE IF NOT EXISTS followup_approvals (
    campaign_id INTEGER NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
    contact_id  INTEGER NOT NULL REFERENCES contacts(id) ON DELETE CASCADE,
    step_number INTEGER NOT NULL,
    recipient   TEXT NOT NULL,
    text_hash   TEXT NOT NULL,
    approved_at TEXT NOT NULL,
    PRIMARY KEY (campaign_id, contact_id, step_number)
);

-- People taken out of one campaign. The contact and anything already sent stay.
-- `stopped` lists the unsent emails that were stopped, so adding back restores them.
CREATE TABLE IF NOT EXISTS campaign_removed (
    campaign_id INTEGER NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
    contact_id  INTEGER NOT NULL REFERENCES contacts(id) ON DELETE CASCADE,
    stopped     TEXT NOT NULL DEFAULT '[]',
    removed_at  TEXT NOT NULL,
    PRIMARY KEY (campaign_id, contact_id)
);

-- People added straight to one campaign (not a list). Kept when someone is
-- removed via campaign_removed.
CREATE TABLE IF NOT EXISTS campaign_people (
    campaign_id INTEGER NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
    contact_id  INTEGER NOT NULL REFERENCES contacts(id) ON DELETE CASCADE,
    added_at    TEXT NOT NULL,
    PRIMARY KEY (campaign_id, contact_id)
);
CREATE INDEX IF NOT EXISTS idx_campaign_people_contact ON campaign_people(contact_id);
