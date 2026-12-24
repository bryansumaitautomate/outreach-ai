"""Per-member sending identities — the "My Mailbox" feature (seam S6).

Each member connects their OWN mailbox through the app: they enter SMTP/IMAP
credentials in a secure form, the app verifies the connection, and sends leave
from their address. No deployment env change, and no member credential is ever
an env var — the password is encrypted at rest (outreach/secrets.py) and the
`mailboxes` row keeps only metadata plus a `secret_ref`.

Everything here is owner-scoped by member email (models.current_actor()), so
one member can never see or use another's mailbox. Public dicts NEVER include
the password or even the secret_ref.

Transport (SMTP send/verify, IMAP read/verify) is delegated to mailer.py and
inbox.py, which take a settings object — this module just loads the right
identity and decrypts the password for that one call.
"""
from __future__ import annotations

import json

from . import models, secrets
from . import db as dbmod

SMTP_SECURITIES = ("starttls", "ssl", "none")
IMAP_SECURITIES = ("ssl", "starttls", "none")

# Columns safe to return to the client (never secret_ref, never a password).
_PUBLIC = (
    "id", "owner_email", "provider", "label", "from_email", "from_name",
    "smtp_host", "smtp_port", "smtp_security", "smtp_user",
    "imap_host", "imap_port", "imap_security", "imap_user", "imap_mailbox",
    "status", "smtp_verified_at", "imap_verified_at", "created_at", "updated_at",
)


class MailboxError(ValueError):
    """Bad or missing mailbox input. Message is safe to show to the user."""


def _public(row) -> dict:
    d = dbmod.row_to_dict(row) or {}
    return {k: d.get(k) for k in _PUBLIC}


def _norm_security(value: str, allowed: tuple, default: str) -> str:
    v = (value or "").strip().lower() or default
    if v not in allowed:
        raise MailboxError(f"security must be one of {', '.join(allowed)}")
    return v


def _req(data: dict, key: str) -> str:
    v = (data.get(key) or "").strip()
    if not v:
        raise MailboxError(f"'{key}' is required")
    return v


# --------------------------------------------------------------------------
# CRUD (owner-scoped)
# --------------------------------------------------------------------------

def list_for(conn, owner: str) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM mailboxes WHERE owner_email=? ORDER BY id", (owner,)
    ).fetchall()
    return [_public(r) for r in rows]


def default_sender(conn, owner: str) -> dict | None:
    """The member's first active, SMTP-verified mailbox (the one the scheduled
    worker and live campaign send transmit from), or None if they have none."""
    if not owner:
        return None
    for mb in list_for(conn, owner):
        if mb.get("smtp_verified_at") and mb.get("status") == "active":
            return mb
    return None


def replies_seen(conn, owner: str | None) -> bool:
    """Whether any of this owner's inboxes is read for replies. Without one,
    the app can't know that somebody answered."""
    return any(o == owner for o, _ in verified_imap_boxes(conn))


def verified_imap_boxes(conn) -> list[tuple[str, int]]:
    """(owner_email, id) for every active mailbox with IMAP verified, across
    all members — used by the scheduled worker to poll replies/bounces."""
    rows = conn.execute(
        "SELECT id, owner_email FROM mailboxes "
        "WHERE status='active' AND imap_verified_at IS NOT NULL ORDER BY id"
    ).fetchall()
    return [(r["owner_email"], r["id"]) for r in rows]


def _row(conn, owner: str, mailbox_id: int):
    """Internal: the full row (incl. secret_ref), owner-scoped, or None."""
    return conn.execute(
        "SELECT * FROM mailboxes WHERE id=? AND owner_email=?",
        (mailbox_id, owner)).fetchone()


def get(conn, owner: str, mailbox_id: int) -> dict | None:
    row = _row(conn, owner, mailbox_id)
    return _public(row) if row is not None else None


def create(conn, owner: str, data: dict) -> dict:
    """Connect a mailbox for `owner`. Stores the password(s) encrypted and
    returns the public mailbox dict (no secrets)."""
    if not owner:
        raise MailboxError("not signed in")
    from_email = _req(data, "from_email")
    smtp_host = _req(data, "smtp_host")
    # SMTP username defaults to the From address (true for Gmail/Workspace and
    # most providers); the member can still override it in the form.
    smtp_user = (data.get("smtp_user") or "").strip() or from_email
    smtp_password = data.get("smtp_password") or ""
    if not smtp_password:
        raise MailboxError("'smtp_password' (app password) is required")
    smtp_security = _norm_security(data.get("smtp_security"), SMTP_SECURITIES, "starttls")
    imap_host = (data.get("imap_host") or "").strip()
    # IMAP username defaults to the SMTP username when an IMAP host is given.
    imap_user = (data.get("imap_user") or "").strip() or (smtp_user if imap_host else "")
    imap_security = _norm_security(data.get("imap_security"), IMAP_SECURITIES, "ssl")
    # Common case: one app password works for both. Default IMAP pw to SMTP's.
    imap_password = data.get("imap_password") or smtp_password

    ref = secrets.new_ref("mbx")
    secrets.put(conn, ref, json.dumps(
        {"smtp_password": smtp_password, "imap_password": imap_password}))

    now = models._now_iso()
    cur = conn.execute(
        "INSERT INTO mailboxes (owner_email, provider, label, from_email, "
        "from_name, smtp_host, smtp_port, smtp_security, smtp_user, "
        "imap_host, imap_port, imap_security, imap_user, imap_mailbox, "
        "secret_ref, status, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (owner, "smtp", (data.get("label") or "").strip() or None, from_email,
         (data.get("from_name") or "").strip() or None,
         smtp_host, int(data.get("smtp_port") or 587), smtp_security, smtp_user,
         imap_host or None, int(data.get("imap_port") or 993), imap_security,
         imap_user or None, (data.get("imap_mailbox") or "INBOX").strip() or "INBOX",
         ref, "active", now, now),
    )
    dbmod.safe_commit(conn)
    mailbox_id = int(cur.lastrowid)
    models.log_event(conn, "mailbox_connected",
                     f"{owner} connected mailbox {from_email}",
                     entity=f"mailbox:{mailbox_id}")
    return get(conn, owner, mailbox_id)


def update_credentials(conn, owner: str, mailbox_id: int, data: dict) -> dict:
    """Update a mailbox's settings and/or password. Changing anything clears
    the matching verified timestamp so it must be re-verified."""
    row = _row(conn, owner, mailbox_id)
    if row is None:
        raise MailboxError("mailbox not found")
    d = dbmod.row_to_dict(row)
    smtp_security = _norm_security(
        data.get("smtp_security") or d["smtp_security"], SMTP_SECURITIES, "starttls")
    imap_security = _norm_security(
        data.get("imap_security") or d["imap_security"], IMAP_SECURITIES, "ssl")
    # Rewrite the stored secret if a new password was supplied.
    if data.get("smtp_password") or data.get("imap_password"):
        smtp_pw = data.get("smtp_password")
        imap_pw = data.get("imap_password")
        if smtp_pw is None or imap_pw is None:
            existing = json.loads(secrets.get(conn, d["secret_ref"]) or "{}")
            smtp_pw = smtp_pw if smtp_pw is not None else existing.get("smtp_password", "")
            imap_pw = imap_pw if imap_pw is not None else existing.get("imap_password", "")
        secrets.put(conn, d["secret_ref"], json.dumps(
            {"smtp_password": smtp_pw or "", "imap_password": imap_pw or ""}))

    now = models._now_iso()
    conn.execute(
        "UPDATE mailboxes SET label=?, from_email=?, from_name=?, smtp_host=?, "
        "smtp_port=?, smtp_security=?, smtp_user=?, imap_host=?, imap_port=?, "
        "imap_security=?, imap_user=?, imap_mailbox=?, "
        "smtp_verified_at=NULL, imap_verified_at=NULL, updated_at=? "
        "WHERE id=? AND owner_email=?",
        ((data.get("label") or d["label"]), (data.get("from_email") or d["from_email"]),
         (data.get("from_name") if "from_name" in data else d["from_name"]),
         (data.get("smtp_host") or d["smtp_host"]),
         int(data.get("smtp_port") or d["smtp_port"]), smtp_security,
         (data.get("smtp_user") or d["smtp_user"]),
         (data.get("imap_host") if "imap_host" in data else d["imap_host"]),
         int(data.get("imap_port") or d["imap_port"]), imap_security,
         (data.get("imap_user") if "imap_user" in data else d["imap_user"]),
         (data.get("imap_mailbox") or d["imap_mailbox"]), now,
         mailbox_id, owner),
    )
    dbmod.safe_commit(conn)
    return get(conn, owner, mailbox_id)


def delete(conn, owner: str, mailbox_id: int) -> bool:
    row = _row(conn, owner, mailbox_id)
    if row is None:
        return False
    d = dbmod.row_to_dict(row)
    conn.execute("DELETE FROM mailboxes WHERE id=? AND owner_email=?",
                 (mailbox_id, owner))
    dbmod.safe_commit(conn)
    try:
        secrets.delete(conn, d["secret_ref"])
    except Exception:
        pass
    models.log_event(conn, "mailbox_removed", f"{owner} removed a mailbox",
                     entity=f"mailbox:{mailbox_id}")
    return True


# --------------------------------------------------------------------------
# Settings builders (decrypt the password for one call)
# --------------------------------------------------------------------------

def _passwords(conn, row_dict) -> dict:
    raw = secrets.get(conn, row_dict["secret_ref"])
    if not raw:
        return {"smtp_password": "", "imap_password": ""}
    try:
        return json.loads(raw)
    except ValueError:
        return {"smtp_password": raw, "imap_password": raw}


def smtp_settings(conn, owner: str, mailbox_id: int):
    from .mailer import SmtpSettings
    row = _row(conn, owner, mailbox_id)
    if row is None:
        raise MailboxError("mailbox not found")
    d = dbmod.row_to_dict(row)
    pw = _passwords(conn, d)
    return SmtpSettings(
        host=d["smtp_host"], port=int(d["smtp_port"]), security=d["smtp_security"],
        user=d["smtp_user"], password=pw.get("smtp_password", ""),
        from_email=d["from_email"], from_name=d.get("from_name") or "")


def imap_settings(conn, owner: str, mailbox_id: int):
    from .inbox import ImapSettings
    row = _row(conn, owner, mailbox_id)
    if row is None:
        raise MailboxError("mailbox not found")
    d = dbmod.row_to_dict(row)
    if not d.get("imap_host"):
        raise MailboxError("no IMAP settings on this mailbox")
    pw = _passwords(conn, d)
    return ImapSettings(
        host=d["imap_host"], port=int(d["imap_port"]), security=d["imap_security"],
        user=d["imap_user"] or "", password=pw.get("imap_password", ""),
        mailbox=d["imap_mailbox"] or "INBOX")


# --------------------------------------------------------------------------
# Verify + test send (explicit, authorized actions)
# --------------------------------------------------------------------------

def _set_verified(conn, owner: str, mailbox_id: int, column: str) -> None:
    conn.execute(
        f"UPDATE mailboxes SET {column}=?, updated_at=? WHERE id=? AND owner_email=?",
        (models._now_iso(), models._now_iso(), mailbox_id, owner))
    dbmod.safe_commit(conn)


def verify_smtp(conn, owner: str, mailbox_id: int) -> dict:
    """Connect + log in over SMTP (no send). On success, record the time."""
    from . import mailer
    st = smtp_settings(conn, owner, mailbox_id)
    mailer.verify_connection(st)            # raises MailerError on failure
    _set_verified(conn, owner, mailbox_id, "smtp_verified_at")
    models.log_event(conn, "mailbox_smtp_verified",
                     f"SMTP verified for mailbox {mailbox_id}",
                     entity=f"mailbox:{mailbox_id}")
    return get(conn, owner, mailbox_id)


def verify_imap(conn, owner: str, mailbox_id: int) -> dict:
    """Connect + log in over IMAP, open the mailbox read-only. Record time."""
    from . import inbox
    st = imap_settings(conn, owner, mailbox_id)
    inbox.verify_imap(st)                    # raises InboxError on failure
    _set_verified(conn, owner, mailbox_id, "imap_verified_at")
    models.log_event(conn, "mailbox_imap_verified",
                     f"IMAP verified for mailbox {mailbox_id}",
                     entity=f"mailbox:{mailbox_id}")
    return get(conn, owner, mailbox_id)


def send_test(conn, owner: str, mailbox_id: int, to_email: str,
              subject: str, body: str, message_id: int | None = None) -> dict:
    """Send ONE real test message from this mailbox to `to_email`. Caller must
    have confirmed the exact sender+recipient. Independent of campaign/live
    sending — this is a deliberate, per-message authorized send. Requires the
    mailbox's SMTP to have been verified first."""
    from . import mailer
    pub = get(conn, owner, mailbox_id)
    if pub is None:
        raise MailboxError("mailbox not found")
    if not pub.get("smtp_verified_at"):
        raise MailboxError("verify SMTP for this mailbox before sending a test")
    to_email = (to_email or "").strip()
    if "@" not in to_email:
        raise MailboxError("a valid test recipient is required")
    st = smtp_settings(conn, owner, mailbox_id)
    mailer.send(to_email, subject or "Outreach test message",
                body or "This is a test message from Outreach.",
                from_email=st.from_email, from_name=st.from_name,
                message_id=message_id, settings=st)   # raises MailerError
    models.log_event(conn, "mailbox_test_sent",
                     f"test email sent from {st.from_email} to {to_email}",
                     entity=f"mailbox:{mailbox_id}")
    return {"ok": True, "from": st.from_email, "to": to_email}


def poll(conn, owner: str, mailbox_id: int) -> dict:
    """Read this member's IMAP mailbox once and process replies/bounces
    through the exact-match pipeline (inbox.run_once): a confirmed reply stops
    that one sequence, a hard bounce suppresses, anything else is left for
    review. Idempotent. Requires IMAP to have been verified first."""
    from . import inbox
    pub = get(conn, owner, mailbox_id)
    if pub is None:
        raise MailboxError("mailbox not found")
    if not pub.get("imap_verified_at"):
        raise MailboxError("verify IMAP for this mailbox before checking replies")
    st = imap_settings(conn, owner, mailbox_id)
    summary = inbox.run_once(conn, settings=st)
    models.log_event(
        conn, "mailbox_polled",
        f"read mailbox {mailbox_id}: {summary.get('replies', 0)} reply(s), "
        f"{summary.get('bounces', 0)} bounce(s), {summary.get('review', 0)} for review",
        entity=f"mailbox:{mailbox_id}")
    return summary
