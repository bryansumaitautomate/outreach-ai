"""Data-access layer: all SQL lives here.

Functions take an open sqlite3 connection as the first argument so they are
easy to unit-test against an in-memory database. Higher layers (api.py,
csv_io.py, seed.py) compose these.
"""
from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any

from . import db as dbmod
from . import personalize, scheduler, verify


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


# --------------------------------------------------------------------------
# Acting member (per-request). The server sets this to the signed-in
# member's email at the start of each request and clears it at the end;
# log_event() reads it so events are attributed without threading an actor
# argument through every call. Thread-local because the server handles each
# request on its own thread over a shared connection.
# --------------------------------------------------------------------------
_actor_tls = threading.local()


def set_actor(email: str | None) -> None:
    _actor_tls.email = (email or None)


def current_actor() -> str | None:
    return getattr(_actor_tls, "email", None)


def _scope(column: str = "owner_email") -> tuple[str, list]:
    """AND-clause that limits rows to the acting member for per-account
    isolation. A NULL owner is legacy/shared and stays visible (production
    backfills NULLs to a real owner, so isolation is then complete). When NO
    actor is set — the scheduled worker, the CLI, tests — nothing is added, so
    those contexts still see everything they must."""
    actor = current_actor()
    if actor is None:
        return "", []
    return f" AND ({column} = ? OR {column} IS NULL)", [actor]


# --------------------------------------------------------------------------
# Events / activity
# --------------------------------------------------------------------------

def log_event(conn: sqlite3.Connection, type_: str, summary: str = "",
              entity: str | None = None, meta: dict | None = None,
              actor: str | None = None) -> int:
    # Attribute to the explicit actor if given, else the per-request member.
    actor = actor or current_actor()
    cur = conn.execute(
        "INSERT INTO events (type, entity, summary, meta, actor) VALUES (?,?,?,?,?)",
        (type_, entity, summary, dbmod.dump_json(meta or {}), actor),
    )
    dbmod.safe_commit(conn)
    return int(cur.lastrowid)


def recent_events(conn: sqlite3.Connection, limit: int = 15) -> list[dict]:
    s, a = _scope("actor")
    rows = conn.execute(
        "SELECT * FROM events WHERE 1=1" + s +
        " ORDER BY datetime(created_at) DESC, id DESC LIMIT ?",
        [*a, limit],
    ).fetchall()
    out = dbmod.rows_to_list(rows)
    for e in out:
        e["meta"] = dbmod.load_json(e.get("meta"), {})
    return out


# --------------------------------------------------------------------------
# Companies
# --------------------------------------------------------------------------

def list_companies(conn, q: str = "", industry: str = "", signal: str = "",
                   limit: int = 500) -> list[dict]:
    sql = "SELECT * FROM companies WHERE 1=1"
    args: list[Any] = []
    if q:
        sql += " AND (name LIKE ? OR domain LIKE ? OR location LIKE ?)"
        like = f"%{q}%"
        args += [like, like, like]
    if industry:
        sql += " AND industry = ?"
        args.append(industry)
    s, a = _scope()
    sql += s
    args += a
    sql += " ORDER BY name LIMIT ?"
    args.append(limit)
    rows = conn.execute(sql, args).fetchall()
    out = dbmod.rows_to_list(rows)
    for c in out:
        c["signals"] = dbmod.load_json(c.get("signals"), [])
    if signal:
        out = [c for c in out if signal in c["signals"]]
    # contact counts (scoped to the acting member too)
    cs, ca = _scope()
    counts = dict(conn.execute(
        "SELECT company_id, COUNT(*) FROM contacts WHERE 1=1" + cs +
        " GROUP BY company_id", ca
    ).fetchall())
    for c in out:
        c["contact_count"] = counts.get(c["id"], 0)
    return out


def get_company(conn, company_id: int) -> dict | None:
    s, a = _scope()
    row = conn.execute("SELECT * FROM companies WHERE id=?" + s,
                       [company_id, *a]).fetchone()
    c = dbmod.row_to_dict(row)
    if c:
        c["signals"] = dbmod.load_json(c.get("signals"), [])
    return c


def upsert_company(conn, data: dict) -> int:
    """Create or update a company.

    Identity: an explicit ``id`` updates exactly that row (used by the
    update API so partial payloads never duplicate or null-out fields when
    the caller merges first); otherwise lookup is by (name, domain).
    """
    signals = data.get("signals", [])
    if isinstance(signals, str):
        signals = [s.strip() for s in signals.split(",") if s.strip()]
    s, a = _scope()
    existing = None
    if data.get("id"):
        existing = conn.execute(
            "SELECT id FROM companies WHERE id=?" + s,
            [data["id"], *a]).fetchone()
    if existing is None:
        existing = conn.execute(
            "SELECT id FROM companies WHERE name=? AND IFNULL(domain,'')=IFNULL(?, '')" + s,
            [data.get("name"), data.get("domain"), *a],
        ).fetchone()
    fields = (
        data.get("name"), data.get("domain"), data.get("industry"),
        data.get("size"), data.get("location"), data.get("website"),
        dbmod.dump_json(signals), data.get("notes"),
    )
    if existing:
        cid = existing["id"]
        conn.execute(
            "UPDATE companies SET name=?,domain=?,industry=?,size=?,location=?,"
            "website=?,signals=?,notes=? WHERE id=?",
            (*fields, cid),
        )
    else:
        cur = conn.execute(
            "INSERT INTO companies (name,domain,industry,size,location,website,"
            "signals,notes,owner_email) VALUES (?,?,?,?,?,?,?,?,?)",
            (*fields, current_actor()),
        )
        cid = int(cur.lastrowid)
    dbmod.safe_commit(conn)
    return cid


def delete_company(conn, company_id: int) -> None:
    s, a = _scope()
    conn.execute("DELETE FROM companies WHERE id=?" + s, [company_id, *a])
    dbmod.safe_commit(conn)


def industries(conn) -> list[str]:
    s, a = _scope()
    rows = conn.execute(
        "SELECT DISTINCT industry FROM companies WHERE industry IS NOT NULL "
        "AND industry<>''" + s + " ORDER BY industry", a
    ).fetchall()
    return [r[0] for r in rows]


def all_signals(conn) -> list[str]:
    seen: dict[str, int] = {}
    s, a = _scope()
    for row in conn.execute("SELECT signals FROM companies WHERE 1=1" + s, a):
        for s in dbmod.load_json(row[0], []):
            seen[s] = seen.get(s, 0) + 1
    return sorted(seen, key=lambda s: (-seen[s], s))


# --------------------------------------------------------------------------
# Contacts
# --------------------------------------------------------------------------

def list_contacts(conn, q: str = "", company_id: int | None = None,
                  email_status: str = "", limit: int = 1000,
                  list_id: int | None = None) -> list[dict]:
    sql = (
        "SELECT ct.*, co.name AS company_name, co.domain AS company_domain, "
        "co.industry AS company_industry FROM contacts ct "
        "LEFT JOIN companies co ON co.id = ct.company_id WHERE 1=1"
    )
    args: list[Any] = []
    if list_id:
        sql += (" AND ct.id IN (SELECT contact_id FROM contact_list_members "
                "WHERE list_id = ?)")
        args.append(list_id)
    if q:
        like = f"%{q}%"
        sql += (" AND (ct.first_name LIKE ? OR ct.last_name LIKE ? OR "
                "ct.email LIKE ? OR ct.title LIKE ? OR co.name LIKE ?)")
        args += [like, like, like, like, like]
    if company_id:
        sql += " AND ct.company_id = ?"
        args.append(company_id)
    if email_status:
        sql += " AND ct.email_status = ?"
        args.append(email_status)
    s, a = _scope("ct.owner_email")
    sql += s
    args += a
    sql += " ORDER BY ct.first_name, ct.last_name LIMIT ?"
    args.append(limit)
    return dbmod.rows_to_list(conn.execute(sql, args).fetchall())


def get_contact(conn, contact_id: int) -> dict | None:
    s, a = _scope("ct.owner_email")
    row = conn.execute(
        "SELECT ct.*, co.name AS company_name, co.industry AS company_industry, "
        "co.location AS company_location FROM contacts ct "
        "LEFT JOIN companies co ON co.id = ct.company_id WHERE ct.id=?" + s,
        [contact_id, *a],
    ).fetchone()
    return dbmod.row_to_dict(row)


def upsert_contact(conn, data: dict) -> int:
    email = verify.normalize(data.get("email"))
    status = verify.classify(email).status if email else "unverified"
    s, a = _scope()
    existing = None
    # An explicit id (edit path) identifies the exact row, so changing the
    # email updates that contact instead of inserting a duplicate. Only when
    # creating (no id) do we dedup by email. Mirrors upsert_company.
    if data.get("id"):
        existing = conn.execute(
            "SELECT id FROM contacts WHERE id=?" + s, [data["id"], *a]).fetchone()
    if existing is None and email:
        existing = conn.execute(
            "SELECT id FROM contacts WHERE email=?" + s, [email, *a]).fetchone()
    fields = (
        data.get("company_id"), data.get("first_name"), data.get("last_name"),
        data.get("title"), email or None, status, data.get("phone"),
        data.get("linkedin"), data.get("location"),
    )
    if existing:
        cid = existing["id"]
        conn.execute(
            "UPDATE contacts SET company_id=?,first_name=?,last_name=?,title=?,"
            "email=?,email_status=?,phone=?,linkedin=?,location=? WHERE id=?",
            (*fields, cid),
        )
    else:
        cur = conn.execute(
            "INSERT INTO contacts (company_id,first_name,last_name,title,email,"
            "email_status,phone,linkedin,location,owner_email) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (*fields, current_actor()),
        )
        cid = int(cur.lastrowid)
        log_event(conn, "contact_added",
                  f"{data.get('first_name','')} {data.get('last_name','')}".strip(),
                  entity=f"contact:{cid}")
    dbmod.safe_commit(conn)
    return cid


def reverify_contact(conn, contact_id: int) -> dict:
    c = get_contact(conn, contact_id)
    if not c:
        raise KeyError(contact_id)
    res = verify.classify(c.get("email"))
    conn.execute("UPDATE contacts SET email_status=? WHERE id=?", (res.status, contact_id))
    dbmod.safe_commit(conn)
    return {"status": res.status, "deliverability": res.deliverability,
            "reasons": res.reasons}


def add_contact_if_absent(conn, data: dict) -> tuple[int, bool]:
    """Insert a contact ONLY when no matching one exists; never overwrite an
    existing record. Match by email, else by (company_id, first+last name).
    Returns (contact_id, created). Used by website enrichment: emails found on
    a page are stored as 'unverified' ("found", not verified)."""
    email = verify.normalize(data.get("email"))
    s, a = _scope()
    if email:
        row = conn.execute("SELECT id FROM contacts WHERE lower(email)=?" + s,
                           [email, *a]).fetchone()
        if row:
            return int(row["id"]), False
    fn = (data.get("first_name") or "").strip()
    ln = (data.get("last_name") or "").strip()
    if fn and data.get("company_id"):
        row = conn.execute(
            "SELECT id FROM contacts WHERE company_id=? AND lower(first_name)=lower(?) "
            "AND lower(IFNULL(last_name,''))=lower(?)" + s,
            [data["company_id"], fn, ln, *a]).fetchone()
        if row:
            return int(row["id"]), False
    cur = conn.execute(
        "INSERT INTO contacts (company_id,first_name,last_name,title,email,"
        "email_status,phone,linkedin,location,owner_email) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (data.get("company_id"), fn or None, ln or None,
         data.get("title") or None, email or None, "unverified",
         None, None, None, current_actor()))
    cid = int(cur.lastrowid)
    log_event(conn, "contact_enriched", (f"{fn} {ln}".strip() or email or "contact"),
              entity=f"contact:{cid}")
    dbmod.safe_commit(conn)
    return cid, True


def delete_contact(conn, contact_id: int) -> None:
    s, a = _scope()
    conn.execute("DELETE FROM contacts WHERE id=?" + s, [contact_id, *a])
    dbmod.safe_commit(conn)


# --------------------------------------------------------------------------
# Contact lists / folders
# --------------------------------------------------------------------------

def create_contact_list(conn, name: str) -> int:
    name = (name or "").strip()[:120]
    if not name:
        raise ValueError("a list name is required")
    cur = conn.execute(
        "INSERT INTO contact_lists (name, owner_email) VALUES (?,?)",
        (name, current_actor()))
    dbmod.safe_commit(conn)
    cid = int(cur.lastrowid)
    log_event(conn, "contact_list_created", name, entity=f"list:{cid}")
    return cid


def list_contact_lists(conn) -> list[dict]:
    s, a = _scope("cl.owner_email")
    rows = conn.execute(
        "SELECT cl.*, (SELECT COUNT(*) FROM contact_list_members m "
        "WHERE m.list_id=cl.id) AS member_count "
        "FROM contact_lists cl WHERE 1=1" + s + " ORDER BY cl.name", a).fetchall()
    return dbmod.rows_to_list(rows)


def get_contact_list(conn, list_id: int) -> dict | None:
    s, a = _scope("owner_email")
    row = conn.execute("SELECT * FROM contact_lists WHERE id=?" + s,
                       [list_id, *a]).fetchone()
    return dbmod.row_to_dict(row)


def rename_contact_list(conn, list_id: int, name: str) -> None:
    if not get_contact_list(conn, list_id):
        raise KeyError(list_id)
    name = (name or "").strip()[:120]
    if not name:
        raise ValueError("a list name is required")
    conn.execute("UPDATE contact_lists SET name=? WHERE id=?", (name, list_id))
    dbmod.safe_commit(conn)


def delete_contact_list(conn, list_id: int) -> None:
    if not get_contact_list(conn, list_id):
        raise KeyError(list_id)
    conn.execute("DELETE FROM contact_list_members WHERE list_id=?", (list_id,))
    conn.execute("DELETE FROM contact_lists WHERE id=?", (list_id,))
    dbmod.safe_commit(conn)


def _owned_contact_ids(conn, contact_ids) -> list[int]:
    """Filter the given ids to contacts the acting member may touch."""
    out = []
    for cid in contact_ids:
        if get_contact(conn, int(cid)):   # get_contact is owner-scoped
            out.append(int(cid))
    return out


def add_contacts_to_list(conn, list_id: int, contact_ids) -> int:
    """Add owned contacts to a list (idempotent). Returns how many were newly
    added. Both the list and the contacts must belong to the acting member."""
    if not get_contact_list(conn, list_id):
        raise KeyError(list_id)
    owned = _owned_contact_ids(conn, contact_ids or [])
    if not owned:
        return 0
    # Which are already members (so the count is right regardless of backend).
    qs = ",".join("?" for _ in owned)
    already = {int(r["contact_id"]) for r in conn.execute(
        f"SELECT contact_id FROM contact_list_members "
        f"WHERE list_id=? AND contact_id IN ({qs})", [list_id, *owned]).fetchall()}
    for cid in owned:
        # Explicit ON CONFLICT ... RETURNING: idempotent + race-safe, and the
        # explicit RETURNING stops the Postgres shim appending its default
        # `RETURNING id` (this join table has no id column; its key is the pair).
        conn.execute(
            "INSERT INTO contact_list_members (list_id, contact_id) VALUES (?,?) "
            "ON CONFLICT (list_id, contact_id) DO NOTHING RETURNING list_id",
            (list_id, cid))
    dbmod.safe_commit(conn)
    return len([c for c in owned if c not in already])


def remove_contact_from_list(conn, list_id: int, contact_id: int) -> None:
    if not get_contact_list(conn, list_id):
        raise KeyError(list_id)
    conn.execute("DELETE FROM contact_list_members WHERE list_id=? AND contact_id=?",
                 (list_id, contact_id))
    dbmod.safe_commit(conn)


def contact_ids_in_list(conn, list_id: int) -> list[int]:
    """Owner-scoped: the contact ids in a list that the acting member owns."""
    if not get_contact_list(conn, list_id):
        raise KeyError(list_id)
    s, a = _scope("ct.owner_email")
    rows = conn.execute(
        "SELECT m.contact_id FROM contact_list_members m "
        "JOIN contacts ct ON ct.id=m.contact_id "
        "WHERE m.list_id=?" + s, [list_id, *a]).fetchall()
    return [int(r["contact_id"]) for r in rows]


# --------------------------------------------------------------------------
# Campaigns & sequence steps
# --------------------------------------------------------------------------

def list_campaigns(conn) -> list[dict]:
    s, a = _scope()
    rows = conn.execute(
        "SELECT * FROM campaigns WHERE 1=1" + s + " ORDER BY id DESC", a).fetchall()
    out = dbmod.rows_to_list(rows)
    for c in out:
        c["step_count"] = conn.execute(
            "SELECT COUNT(*) FROM sequence_steps WHERE campaign_id=?", (c["id"],)
        ).fetchone()[0]
        c["message_count"] = conn.execute(
            "SELECT COUNT(*) FROM messages WHERE campaign_id=?", (c["id"],)
        ).fetchone()[0]
        # Outcome breakdown so the campaigns list can show what happened
        # (sent / replied / bounced / still-needs-review …) at a glance.
        stats = {}
        for r in conn.execute(
                "SELECT status, COUNT(*) FROM messages WHERE campaign_id=? "
                "GROUP BY status", (c["id"],)).fetchall():
            stats[r[0]] = r[1]
        c["stats"] = stats
    return out


def get_campaign(conn, campaign_id: int) -> dict | None:
    s, a = _scope()
    row = conn.execute("SELECT * FROM campaigns WHERE id=?" + s,
                       [campaign_id, *a]).fetchone()
    c = dbmod.row_to_dict(row)
    if not c:
        return None
    c["steps"] = dbmod.rows_to_list(conn.execute(
        "SELECT * FROM sequence_steps WHERE campaign_id=? ORDER BY step_number",
        (campaign_id,),
    ).fetchall())
    return c


def create_campaign(conn, data: dict) -> int:
    from . import config, timezones
    d = config.DEFAULTS
    tz = data.get("timezone", d["timezone"]) or d["timezone"]
    if not timezones.is_valid_zone(tz):
        raise ValueError(f"unknown timezone '{tz}'")
    owner = data.get("owner_email") or current_actor()
    cur = conn.execute(
        "INSERT INTO campaigns (name,status,from_name,from_email,daily_limit,"
        "quiet_start,quiet_end,timezone,approval_required,owner_email) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            data.get("name", "Untitled campaign"),
            data.get("status", "draft"),
            data.get("from_name"), data.get("from_email"),
            int(data.get("daily_limit", d["daily_limit"])),
            data.get("quiet_start", d["quiet_start"]),
            data.get("quiet_end", d["quiet_end"]),
            tz,
            1 if data.get("approval_required", d["approval_required"]) else 0,
            owner,
        ),
    )
    cid = int(cur.lastrowid)
    dbmod.safe_commit(conn)
    log_event(conn, "campaign_created", data.get("name", ""), entity=f"campaign:{cid}")
    return cid


def update_campaign(conn, campaign_id: int, data: dict) -> None:
    from . import timezones
    allowed = ["name", "status", "from_name", "from_email", "daily_limit",
               "quiet_start", "quiet_end", "timezone", "approval_required"]
    sets, args = [], []
    for k in allowed:
        if k in data:
            v = data[k]
            if k == "approval_required":
                v = 1 if v else 0
            elif k == "timezone":
                if not timezones.is_valid_zone(v):
                    raise ValueError(f"unknown timezone '{v}'")
            sets.append(f"{k}=?")
            args.append(v)
    if not sets:
        return
    args.append(campaign_id)
    conn.execute(f"UPDATE campaigns SET {','.join(sets)} WHERE id=?", args)
    dbmod.safe_commit(conn)


def delete_campaign(conn, campaign_id: int) -> None:
    s, a = _scope()
    conn.execute("DELETE FROM campaigns WHERE id=?" + s, [campaign_id, *a])
    dbmod.safe_commit(conn)


def set_steps(conn, campaign_id: int, steps: list[dict]) -> None:
    conn.execute("DELETE FROM sequence_steps WHERE campaign_id=?", (campaign_id,))
    for i, s in enumerate(steps, start=1):
        conn.execute(
            "INSERT INTO sequence_steps (campaign_id,step_number,wait_days,subject,body)"
            " VALUES (?,?,?,?,?)",
            (campaign_id, i, int(s.get("wait_days", 0)),
             s.get("subject", ""), s.get("body", "")),
        )
    dbmod.safe_commit(conn)


# --------------------------------------------------------------------------
# Message generation & review queue
# --------------------------------------------------------------------------

def sender_name_for(conn, campaign: dict) -> str:
    """The name recipients see on this campaign's email. Uses the campaign's
    own From name, else the name the send path falls back to (connected domain,
    then default mailbox), so the signature always matches the From header."""
    name = (campaign.get("from_name") or "").strip()
    if name:
        return name
    owner = campaign.get("owner_email") or current_actor()
    if not owner:
        return ""
    row = conn.execute(
        "SELECT from_name FROM sending_domains WHERE (owner_email=? OR owner_email IS NULL) "
        "AND provider IS NOT NULL AND provider_status='verified' "
        "AND from_email IS NOT NULL AND from_email!='' ORDER BY id LIMIT 1",
        (owner,)).fetchone()
    if row is not None and (row["from_name"] or "").strip():
        return row["from_name"].strip()
    from . import mailboxes
    mailbox = mailboxes.default_sender(conn, owner)
    return ((mailbox or {}).get("from_name") or "").strip()


def _render_step(contact, company, step: dict, sender: str) -> tuple[str, str, dict]:
    from . import drafter
    rendered = personalize.render_message(
        step["subject"], step["body"],
        personalize.build_context(contact, company, sender))
    return rendered["subject"], drafter._ensure_signature(rendered["body"], sender), rendered


def refresh_template_drafts(conn, campaign_id: int, step_number: int,
                            old_step: dict | None = None) -> int:
    """Bring untouched pending drafts up to date with the current template and
    sender name. A draft is only replaced when its text is exactly what
    ``old_step`` (default: the current step) rendered, so hand-edited,
    AI-written and approved drafts are never overwritten."""
    campaign = get_campaign(conn, campaign_id)
    step = next((s for s in (campaign or {}).get("steps", [])
                 if s["step_number"] == step_number), None)
    if not step:
        return 0
    old_step = old_step or step
    sender = sender_name_for(conn, campaign)
    changed = 0
    rows = conn.execute(
        "SELECT id,contact_id,subject,body,revision FROM messages "
        "WHERE campaign_id=? AND step_number=? AND status='pending_approval'",
        (campaign_id, step_number)).fetchall()
    for m in rows:
        ct = get_contact(conn, m["contact_id"])
        if not ct:
            continue
        company = get_company(conn, ct["company_id"]) if ct.get("company_id") else None
        originals = set()
        for name in {sender, (campaign.get("from_name") or "").strip(), ""}:
            subject, signed, raw = _render_step(ct, company, old_step, name)
            originals |= {(subject, signed), (subject, raw["body"])}
        if (m["subject"], m["body"]) not in originals:
            continue
        subject, body, _ = _render_step(ct, company, step, sender)
        if (subject, body) == (m["subject"], m["body"]):
            continue
        try:
            update_message_content(conn, m["id"], subject, body, m["revision"])
            changed += 1
        except StaleReviewError:
            continue        # edited or approved meanwhile: leave it alone
    return changed


def reopen_if_unfinished(conn, campaign_id: int) -> bool:
    """A completed campaign that gains new drafts or follow-ups goes back to
    active; the worker skips completed ones, so the new work would never send.
    Left closed if approved mail is waiting, since that means someone closed it
    by hand and reopening would release that mail."""
    campaign = get_campaign(conn, campaign_id)
    if not campaign or campaign["status"] != "completed":
        return False
    if conn.execute("SELECT 1 FROM messages WHERE campaign_id=? AND status IN "
                    "('approved','scheduled') LIMIT 1", (campaign_id,)).fetchone():
        return False
    if campaign_sending_complete(conn, campaign_id):
        return False
    update_campaign(conn, campaign_id, {"status": "active"})
    return True


def generate_messages(conn, campaign_id: int, contact_ids: list[int] | None = None,
                      step_number: int = 1, use_ai: bool = False,
                      ai_client=None) -> dict:
    """Render step-N drafts for the given contacts (or all contacts).

    Drafts start in 'pending_approval' (approval-by-default). Contacts that
    are suppressed or lack a usable email are skipped and reported.

    When ``use_ai`` is set AND AI drafting is enabled, each draft's subject and
    body are written by the model (per contact) instead of the token template;
    any single AI failure falls back to the template for that contact so a
    whole batch is never lost. AI-written or not, every draft lands in
    'pending_approval' — nothing is approved or sent here. ``ai_client`` is
    injected by tests.
    """
    campaign = get_campaign(conn, campaign_id)
    if not campaign:
        raise KeyError(campaign_id)
    step = next((s for s in campaign["steps"] if s["step_number"] == step_number), None)
    if not step:
        raise ValueError(f"campaign has no step {step_number}")

    if contact_ids is not None:     # an empty audience means nobody, not everybody
        wanted = set(contact_ids)
        contacts = [c for c in list_contacts(conn, limit=100000)
                    if c["id"] in wanted]
    else:
        contacts = list_contacts(conn, limit=100000)

    ai_on, ai_key, ai_model, ai_provider, drafter = False, None, None, None, None
    if use_ai:
        from . import drafter as _drafter
        drafter = _drafter
        if ai_client is not None:          # tests inject a client directly
            ai_on = True
        elif drafter.is_enabled(conn):     # acting member's own stored key
            ai_key, ai_model, ai_provider = drafter._key_and_model(
                conn, current_actor())
            ai_on = bool(ai_key)
            if ai_on:
                ai_client = drafter._tracked_client(conn, ai_key, ai_model, ai_provider)

    sup_emails, sup_domains = suppression_sets(conn)
    sender = sender_name_for(conn, campaign)
    created, skipped, ai_written, ai_failed = 0, [], 0, 0
    for ct in contacts:
        email = (ct.get("email") or "").strip().lower()
        if not email:
            skipped.append({"contact_id": ct["id"], "reason": "no_email"})
            continue
        if scheduler.is_suppressed(email, sup_emails, sup_domains):
            skipped.append({"contact_id": ct["id"], "reason": "suppressed"})
            continue
        # Avoid duplicate draft for same (campaign, contact, step).
        dup = conn.execute(
            "SELECT id FROM messages WHERE campaign_id=? AND contact_id=? AND step_number=?",
            (campaign_id, ct["id"], step_number),
        ).fetchone()
        if dup:
            skipped.append({"contact_id": ct["id"], "reason": "already_exists"})
            continue
        company = get_company(conn, ct["company_id"]) if ct.get("company_id") else None
        subject, body, rendered = _render_step(ct, company, step, sender)
        note = {"missing": rendered["missing_tokens"],
                "unknown": rendered["unknown_tokens"]}
        if ai_on:
            # AI-write this draft; on any failure fall back to the template so a
            # single contact never loses the whole batch. Still pending_approval.
            try:
                ai = drafter.draft_fields(ct, company or {}, dict(campaign, from_name=sender),
                                          step_number, api_key=ai_key,
                                          model=ai_model, provider=ai_provider,
                                          client=ai_client)
                subject, body = ai["subject"], ai["body"]
                note["ai"] = True
                ai_written += 1
            except drafter.DraftError as e:
                note["ai_error"] = str(e)[:200]
                ai_failed += 1
        conn.execute(
            "INSERT INTO messages (campaign_id,contact_id,step_number,subject,body,"
            "token_notes,status) VALUES (?,?,?,?,?,?, 'pending_approval')",
            (campaign_id, ct["id"], step_number, subject, body,
             dbmod.dump_json(note)),
        )
        created += 1
    dbmod.safe_commit(conn)
    log_event(conn, "messages_generated",
              f"{created} draft(s) for {campaign['name']}",
              entity=f"campaign:{campaign_id}",
              meta={"created": created, "ai_written": ai_written,
                    "ai_failed": ai_failed})
    if created:
        reopen_if_unfinished(conn, campaign_id)
    return {"created": created, "skipped": skipped,
            "ai_written": ai_written, "ai_failed": ai_failed}


def _as_naive_utc(dt: datetime) -> datetime:
    """Collapse an aware datetime to naive UTC so sent_at (which may be aware
    from the worker or naive from a sim) can be compared without a mismatch."""
    return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo else dt


def _followup_due(sent_at, now: datetime, wait_days: int) -> bool:
    """True when wait_days have elapsed since a prior step's send time."""
    if not sent_at or not isinstance(sent_at, str):
        return False
    try:
        when = datetime.fromisoformat(sent_at.strip())
    except ValueError:
        return False
    from datetime import timedelta
    return _as_naive_utc(when) + timedelta(days=max(0, wait_days)) <= _as_naive_utc(now)


def generate_due_followups(conn, campaign_id: int, now: datetime | None = None,
                           use_ai: bool = False) -> dict:
    """Autonomously advance multi-step sequences.

    For each follow-up step, draft it for every contact who received the PRIOR
    step (a 'sent' message) at least ``wait_days`` ago and has NOT replied,
    bounced, or been suppressed — and does not already have this step. New
    drafts land in 'pending_approval'.

    IMPORTANT: this automates the DRAFTING and TIMING of follow-ups, not the
    sending. Live sends still require human approval (the permanent gate);
    these follow-ups simply appear in the review queue when they come due.
    Idempotent — generate_messages skips an existing (campaign,contact,step),
    so repeated passes never duplicate a follow-up.
    """
    now = now or datetime.now(timezone.utc)
    campaign = get_campaign(conn, campaign_id)
    if not campaign:
        raise KeyError(campaign_id)
    steps = sorted(campaign["steps"], key=lambda s: s["step_number"])
    if len(steps) < 2:
        return {"created": 0, "advanced_steps": 0}
    created, advanced = 0, 0
    for idx in range(1, len(steps)):
        step = steps[idx]
        prev = steps[idx - 1]
        wait = max(0, int(step.get("wait_days") or 0))
        rows = conn.execute(
            "SELECT contact_id, sent_at FROM messages "
            "WHERE campaign_id=? AND step_number=? AND status='sent'",
            (campaign_id, prev["step_number"]),
        ).fetchall()
        due_contacts = []
        for r in rows:
            cid = r["contact_id"]
            if not _followup_due(r["sent_at"], now, wait):
                continue
            # Replied or bounced anywhere in this campaign => stop the sequence.
            if conn.execute(
                "SELECT 1 FROM messages WHERE campaign_id=? AND contact_id=? "
                "AND status IN ('replied','bounced') LIMIT 1",
                (campaign_id, cid),
            ).fetchone():
                continue
            # Already advanced to this step?
            if conn.execute(
                "SELECT 1 FROM messages WHERE campaign_id=? AND contact_id=? "
                "AND step_number=? LIMIT 1",
                (campaign_id, cid, step["step_number"]),
            ).fetchone():
                continue
            due_contacts.append(cid)
        if due_contacts:
            res = generate_messages(conn, campaign_id, due_contacts,
                                    step_number=step["step_number"], use_ai=use_ai)
            created += res["created"]
            if res["created"]:
                advanced += 1
    return {"created": created, "advanced_steps": advanced}


def campaign_sending_complete(conn, campaign_id: int) -> bool:
    """True when a campaign has sent everything it ever will and nothing is
    still in flight — i.e. it is safe to mark 'completed' and stop the worker
    from re-scanning it every pass.

    A campaign is complete when it has at least one message and:
      * no message is pending_approval / approved / scheduled (nothing waiting
        to be reviewed, sent, or dripped), AND
      * no contact is still owed a later sequence step: for every step before
        the last, every contact who received it ('sent') has either replied,
        bounced, or already advanced to the next step. This is what keeps a
        multi-step campaign from completing after step 1 while follow-ups are
        still due to drip (their drafts just are not generated yet).

    Conservative on purpose: when in doubt it returns False, so a campaign is
    never completed while work could still happen. Adding contacts or drafts
    later and re-activating resumes it normally.
    """
    campaign = get_campaign(conn, campaign_id)
    if not campaign:
        return False
    total = conn.execute("SELECT COUNT(*) FROM messages WHERE campaign_id=?",
                         (campaign_id,)).fetchone()[0]
    if not total:
        return False
    if conn.execute(
        "SELECT 1 FROM messages WHERE campaign_id=? AND status IN "
        "('pending_approval','approved','scheduled') LIMIT 1",
        (campaign_id,)).fetchone():
        return False
    steps = sorted(campaign["steps"], key=lambda s: s["step_number"])
    for idx in range(len(steps) - 1):
        cur, nxt = steps[idx]["step_number"], steps[idx + 1]["step_number"]
        owed = conn.execute(
            "SELECT 1 FROM messages m WHERE m.campaign_id=? AND m.step_number=? "
            "AND m.status='sent' "
            "AND NOT EXISTS (SELECT 1 FROM messages r WHERE r.campaign_id=m.campaign_id "
            "    AND r.contact_id=m.contact_id AND r.status IN ('replied','bounced')) "
            "AND NOT EXISTS (SELECT 1 FROM messages n WHERE n.campaign_id=m.campaign_id "
            "    AND n.contact_id=m.contact_id AND n.step_number=?) LIMIT 1",
            (campaign_id, cur, nxt)).fetchone()
        if owed:
            return False
    return True


def preview_message(conn, campaign_id: int, contact_id: int | None = None,
                    step_number: int = 1) -> dict:
    """Render the step-N offer a contact would receive, WITHOUT persisting a
    draft or logging anything. Read-only: used by the campaign preview.

    If contact_id is None, the first contact that has an email is used, so a
    preview is possible before anyone is chosen. Token health (missing /
    unknown placeholders) is returned alongside the rendered text.
    """
    campaign = get_campaign(conn, campaign_id)
    if not campaign:
        raise KeyError(campaign_id)
    step = next((s for s in campaign["steps"] if s["step_number"] == step_number), None)
    if not step:
        raise ValueError(f"campaign has no step {step_number}")
    if contact_id is None:
        row = conn.execute(
            "SELECT id FROM contacts WHERE email IS NOT NULL AND email<>'' "
            "ORDER BY id LIMIT 1").fetchone()
        if row is None:
            raise ValueError("no contact with an email to preview")
        contact_id = int(row["id"])
    ct = get_contact(conn, contact_id)
    if ct is None:
        raise ValueError("contact not found")
    company = get_company(conn, ct["company_id"]) if ct.get("company_id") else None
    sender = sender_name_for(conn, campaign)
    subject, body_text, rendered = _render_step(ct, company, step, sender)
    to_name = f"{ct.get('first_name', '') or ''} {ct.get('last_name', '') or ''}".strip()
    return {
        "campaign_id": campaign_id,
        "contact_id": contact_id,
        "step_number": step_number,
        "wait_days": step.get("wait_days", 0),
        "to_name": to_name,
        "to_email": ct.get("email"),
        "from_name": sender or None,
        "from_email": campaign.get("from_email"),
        "subject": subject,
        "body": body_text,
        "missing_tokens": rendered["missing_tokens"],
        "unknown_tokens": rendered["unknown_tokens"],
        "needs_review": rendered["needs_review"],
    }


def sender_domain_warning(conn, from_email: str | None) -> str | None:
    """Warn when a campaign's from_email uses a domain that isn't saved on
    the sending-domain page (or is saved only for the wrong role). Advisory
    only — never blocks; the sending-domain list is operator-asserted and
    this build verifies no DNS. Returns None when there's nothing to warn
    about (no address, or the domain is saved for sending/email)."""
    email = (from_email or "").strip().lower()
    if "@" not in email:
        return None
    domain = email.rsplit("@", 1)[1].strip()
    if not domain:
        return None
    rows = conn.execute(
        "SELECT role FROM sending_domains WHERE domain=?", (domain,)).fetchall()
    if not rows:
        return (f"'{domain}' isn't on your sending-domain list — add it on the "
                f"Sending domain page so SPF/DKIM/DMARC guidance applies.")
    roles = {r["role"] for r in rows}
    if "sending" not in roles:
        return (f"'{domain}' is saved only as an {'/'.join(sorted(roles))} "
                f"domain, not a sending domain.")
    return None


def list_messages(conn, status: str = "", campaign_id: int | None = None,
                  limit: int = 500) -> list[dict]:
    sql = (
        "SELECT m.*, ct.first_name, ct.last_name, ct.email, ct.email_status, "
        "co.name AS company_name, cp.name AS campaign_name "
        "FROM messages m "
        "JOIN contacts ct ON ct.id = m.contact_id "
        "LEFT JOIN companies co ON co.id = ct.company_id "
        "JOIN campaigns cp ON cp.id = m.campaign_id WHERE 1=1"
    )
    args: list[Any] = []
    if status:
        sql += " AND m.status = ?"
        args.append(status)
    if campaign_id:
        sql += " AND m.campaign_id = ?"
        args.append(campaign_id)
    s, a = _scope("cp.owner_email")
    sql += s
    args += a
    sql += " ORDER BY m.updated_at DESC, m.id DESC LIMIT ?"
    args.append(limit)
    out = dbmod.rows_to_list(conn.execute(sql, args).fetchall())
    for m in out:
        m["token_notes"] = dbmod.load_json(m.get("token_notes"), {})
    return out


def get_message(conn, message_id: int) -> dict | None:
    s, a = _scope("ct.owner_email")
    row = conn.execute(
        "SELECT m.*, ct.first_name, ct.last_name, ct.email, co.name AS company_name "
        "FROM messages m JOIN contacts ct ON ct.id=m.contact_id "
        "LEFT JOIN companies co ON co.id=ct.company_id WHERE m.id=?" + s,
        [message_id, *a],
    ).fetchone()
    m = dbmod.row_to_dict(row)
    if m:
        m["token_notes"] = dbmod.load_json(m.get("token_notes"), {})
    return m


class StaleReviewError(ValueError):
    """The reviewer's screen no longer matches current state (content
    revision or recipient changed). Surfaced as HTTP 409 with a refresh
    prompt; the current values are named in the message."""


_NON_TERMINAL_STATUSES = "('pending_approval','approved','scheduled')"


def update_message_content(conn, message_id: int, subject: str, body: str,
                           expected_revision: int) -> None:
    """Edit a draft, bound to the revision the editor opened.

    * Stale editor (revision changed meanwhile) -> StaleReviewError: no
      edit lands blind.
    * Changed content never inherits stale approval: evidence and the
      recipient binding are cleared, the draft returns to pending_approval,
      any schedule is cancelled, and revision is incremented (collision-
      safe: the increment rides the same conditional UPDATE).
    * Terminal states (sent/replied/bounced/skipped) are not editable.
    """
    cur = conn.execute(
        "UPDATE messages SET subject=?, body=?, status='pending_approval', "
        "approved_at=NULL, approved_recipient=NULL, scheduled_at=NULL, "
        "revision=revision+1, updated_at=? "
        "WHERE id=? AND revision=? AND status IN " + _NON_TERMINAL_STATUSES,
        (subject, body, _now_iso(), message_id, expected_revision),
    )
    if cur.rowcount == 0:
        conn.rollback()  # the failed UPDATE left an implicit txn: end it
        raise StaleReviewError(
            "message changed or closed since you opened it — refresh and retry")
    dbmod.safe_commit(conn)
    log_event(conn, "message_edited", entity=f"message:{message_id}")


def _set_status(conn, message_id: int, status: str, **extra) -> None:
    sets = ["status=?", "updated_at=?"]
    args: list[Any] = [status, _now_iso()]
    for k, v in extra.items():
        sets.append(f"{k}=?")
        args.append(v)
    args.append(message_id)
    conn.execute(f"UPDATE messages SET {','.join(sets)} WHERE id=?", args)
    dbmod.safe_commit(conn)


def approve_message(conn, message_id: int, expected_revision: int,
                    expected_recipient: str) -> None:
    """Grant approval evidence bound to BOTH the reviewed content revision
    and the reviewed recipient address, atomically.

    * Revision mismatch   -> StaleReviewError (refresh + re-review): a
      stale review can never approve content it did not see.
    * Recipient mismatch  -> StaleReviewError naming the CURRENT address:
      if the contact's email changed after the review screen loaded, the
      approval is refused instead of silently covering a different
      recipient. Re-approval happens against the refreshed values.
    * The conditional UPDATE makes the grant atomic — no check-then-write
      race; concurrent edits/dispatches make it match nothing.
    * Idempotent only for already-evidenced ELIGIBLE states at the matching
      revision/recipient; terminal states are always refused.
    """
    with dbmod.atomic(conn):
        row = conn.execute(
            "SELECT m.status, m.approved_at, m.approved_recipient, m.revision, "
            "ct.email AS current_email "
            "FROM messages m JOIN contacts ct ON ct.id = m.contact_id "
            "WHERE m.id=?", (message_id,)).fetchone()
        if row is None:
            raise ValueError("message not found")
        current_email = (row["current_email"] or "").strip().lower()
        expected_recipient = (expected_recipient or "").strip().lower()
        if not current_email:
            raise ValueError("contact has no email address to approve for")
        if row["revision"] != expected_revision:
            raise StaleReviewError(
                "content changed since review — refresh the review queue "
                "and re-review")
        if current_email != expected_recipient:
            raise StaleReviewError(
                f"recipient changed since review — it is now "
                f"{current_email}; refresh and re-review")
        if row["status"] not in ("pending_approval", "approved", "scheduled"):
            raise ValueError(
                f"message in status '{row['status']}' cannot be approved")
        now = _now_iso()
        cur = conn.execute(
            "UPDATE messages SET "
            "  status = CASE WHEN status='pending_approval' THEN 'approved' "
            "           ELSE status END, "
            "  approved_at=?, approved_recipient=?, updated_at=? "
            "WHERE id=? AND revision=? AND status IN "
            + _NON_TERMINAL_STATUSES,
            (now, expected_recipient, now, message_id, expected_revision),
        )
        if cur.rowcount == 0:
            # Same-connection writes are serialized, so this is defensive.
            raise StaleReviewError(
                "message state changed during approval — refresh and retry")
    log_event(conn, "message_approved", entity=f"message:{message_id}")


def reject_message(conn, message_id: int) -> None:
    """Skip a draft. Conditional: can never overwrite a dispatched or
    otherwise terminal state (sent/replied/bounced/skipped)."""
    cur = conn.execute(
        "UPDATE messages SET status='skipped', updated_at=? "
        "WHERE id=? AND status IN " + _NON_TERMINAL_STATUSES,
        (_now_iso(), message_id),
    )
    if cur.rowcount == 0:
        conn.rollback()  # end the implicit txn the failed UPDATE opened
        raise ValueError(
            "message was already dispatched or closed — cannot skip")
    dbmod.safe_commit(conn)
    log_event(conn, "message_skipped", entity=f"message:{message_id}")


_UNSENT_STATUSES = "('pending_approval','approved','scheduled','skipped')"


def restore_message(conn, message_id: int) -> None:
    """Undo a reject: a skipped draft returns to the review queue.

    It comes back unapproved at a new revision, so it can never ride on an old
    approval. Refused when sending to this person is no longer appropriate
    (they are suppressed, or already replied/bounced in this campaign) — those
    drafts were skipped for a reason a click must not override."""
    row = conn.execute(
        "SELECT m.campaign_id, m.contact_id, m.status, ct.email FROM messages m "
        "JOIN contacts ct ON ct.id=m.contact_id WHERE m.id=?", (message_id,)).fetchone()
    if row is None:
        raise ValueError("message not found")
    if row["status"] != "skipped":
        raise ValueError("only a rejected draft can be restored")
    email = (row["email"] or "").strip().lower()
    if email and scheduler.is_suppressed(email, *suppression_sets(conn)):
        raise ValueError(f"{email} is on your do-not-email list")
    if conn.execute(
            "SELECT 1 FROM messages WHERE campaign_id=? AND contact_id=? "
            "AND status IN ('replied','bounced') LIMIT 1",
            (row["campaign_id"], row["contact_id"])).fetchone():
        raise ValueError("this contact already replied or bounced in this campaign")
    cur = conn.execute(
        "UPDATE messages SET status='pending_approval', approved_at=NULL, "
        "approved_recipient=NULL, scheduled_at=NULL, revision=revision+1, updated_at=? "
        "WHERE id=? AND status='skipped'", (_now_iso(), message_id))
    if cur.rowcount == 0:
        conn.rollback()
        raise ValueError("message changed — refresh and retry")
    dbmod.safe_commit(conn)
    log_event(conn, "message_restored", entity=f"message:{message_id}")
    reopen_if_unfinished(conn, row["campaign_id"])


def delete_message(conn, message_id: int) -> None:
    """Permanently remove a draft that was never sent, so the contact can be
    drafted afresh. Sent, replied and bounced messages are the record of what
    actually happened and are never deletable. Follow-up drafts are refused
    too: the worker re-creates a missing follow-up when it comes due, so
    deleting one would silently bring it back — rejecting is what stops it."""
    row = conn.execute(
        "SELECT campaign_id, contact_id, step_number, status FROM messages WHERE id=?",
        (message_id,)).fetchone()
    if row is None:
        raise ValueError("message not found")
    if row["status"] not in ("pending_approval", "approved", "scheduled", "skipped"):
        raise ValueError("already sent — it stays as part of your history")
    if row["step_number"] > 1:
        raise ValueError("follow-ups are re-created automatically — reject it instead")
    cur = conn.execute(
        "DELETE FROM messages WHERE id=? AND status IN " + _UNSENT_STATUSES,
        (message_id,))
    if cur.rowcount == 0:
        conn.rollback()
        raise ValueError("message changed — refresh and retry")
    dbmod.safe_commit(conn)
    log_event(conn, "message_deleted", entity=f"campaign:{row['campaign_id']}",
              meta={"message_id": message_id, "contact_id": row["contact_id"],
                    "was": row["status"]})


def schedule_message(conn, message_id: int, when_iso: str,
                     expected_revision: int) -> None:
    """Atomically transition approved -> scheduled, bound to the revision.

    Only a row that is currently 'approved' WITH evidence at the expected
    revision becomes 'scheduled'. Scheduling can never apply to an
    unapproved draft, invent evidence, or land on content changed since
    approval — a concurrent edit/dispatch makes the UPDATE match nothing
    and the scheduling is refused.

    `when_iso` is resolved against the campaign's stored zone and stored
    as an absolute UTC instant (aware ISO-8601). A naive value is read as
    local wall-clock time in that zone, applying the DST gap/fold policy
    in timezones.py; a value that already carries an offset is respected
    and converted to UTC. This replaces the old naive wall-clock store, so
    dispatch compares absolute instants (DST-safe). A malformed value is
    rejected before any state changes.
    """
    from . import timezones
    row = conn.execute(
        "SELECT c.timezone AS tz FROM messages m JOIN campaigns c "
        "ON c.id = m.campaign_id WHERE m.id=?", (message_id,)).fetchone()
    zone = (row["tz"] if row else None) or timezones.DEFAULT_ZONE
    try:
        when_iso = timezones.normalize_to_utc(when_iso, zone)
    except (ValueError, TypeError):
        raise ValueError("scheduled time must be an ISO datetime")
    cur = conn.execute(
        "UPDATE messages SET status='scheduled', scheduled_at=?, updated_at=? "
        "WHERE id=? AND status='approved' AND approved_at IS NOT NULL "
        "AND revision=?",
        (when_iso, _now_iso(), message_id, expected_revision),
    )
    if cur.rowcount == 0:
        conn.rollback()  # end the implicit txn the failed UPDATE opened
        raise ValueError(
            "scheduling requires approval of the current revision — the "
            "draft stays in review")
    dbmod.safe_commit(conn)
    log_event(conn, "message_scheduled", entity=f"message:{message_id}")


def mark_replied(conn, message_id: int) -> None:
    """Record a reply. Conditional: only a dispatched ('sent') message can
    become replied — never a live draft or another terminal state."""
    cur = conn.execute(
        "UPDATE messages SET status='replied', updated_at=? "
        "WHERE id=? AND status='sent'",
        (_now_iso(), message_id),
    )
    if cur.rowcount == 0:
        conn.rollback()  # end the implicit txn the failed UPDATE opened
        raise ValueError("only a sent message can be marked replied")
    dbmod.safe_commit(conn)
    log_event(conn, "message_replied", entity=f"message:{message_id}")


def record_bounce(conn, message_id: int) -> None:
    """Bounce safeguard — atomic and recipient-bound.

    Restricted to 'sent' messages WITH recipient evidence: the suppressed
    address is approved_recipient — the exact address the dispatched
    message actually covered — never the contact's current address, which
    may have changed since the send. Legacy sent rows without evidence are
    refused (fail-closed; suppress manually if needed). Sibling drafts are
    skipped only when they still target that same recipient address. The
    status change, the suppression, and the sibling skips commit together
    or not at all; a failure partway rolls the whole unit back.
    """
    with dbmod.atomic(conn):
        msg = get_message(conn, message_id)
        if msg is None:
            raise ValueError("message not found")
        # Validate BOTH evidence values in Python (strip-based, so tabs and
        # newlines count as blank too — SQLite TRIM only removes spaces)
        # BEFORE any mutation. Blank/whitespace evidence is treated as
        # missing and refused.
        approved_at = (msg.get("approved_at") or "").strip()
        recipient = (msg.get("approved_recipient") or "").strip().lower()
        if not approved_at or not recipient:
            raise ValueError(
                "bounce requires a sent message with non-blank recipient "
                "evidence — suppress the address manually if needed")
        cur = conn.execute(
            "UPDATE messages SET status='bounced', updated_at=? "
            "WHERE id=? AND status='sent'",
            (_now_iso(), message_id),
        )
        if cur.rowcount == 0:
            raise ValueError(
                "bounce requires a sent message with recipient evidence — "
                "suppress the address manually if needed")
        add_suppression(conn, email=recipient, reason="bounce",
                        note=f"auto from message {message_id}")
        # Stop other not-yet-dispatched drafts to the SAME recipient only;
        # drafts to a since-changed address are not implicated by this bounce.
        conn.execute(
            "UPDATE messages SET status='skipped', updated_at=? "
            "WHERE contact_id=? AND status IN "
            "('pending_approval','approved','scheduled') "
            "AND EXISTS (SELECT 1 FROM contacts ct WHERE ct.id=messages.contact_id "
            "            AND LOWER(IFNULL(ct.email,''))=LOWER(?))",
            (_now_iso(), msg["contact_id"], recipient),
        )
        log_event(conn, "message_bounced", entity=f"message:{message_id}")


# Provider delivery-event types that permanently suppress an address, mapped
# to the suppression reason they record. Everything else (soft bounces,
# deferrals, delivered, opened, ...) is recorded but never suppresses.
_SUPPRESSING_EVENTS = {
    "bounce": "bounce", "hard_bounce": "bounce", "hardbounce": "bounce",
    "permanent": "bounce", "blocked": "bounce",
    "complaint": "complaint", "complained": "complaint",
    "spam": "complaint", "spamreport": "complaint", "abuse": "complaint",
}
_TRANSIENT_EVENTS = {
    "soft_bounce", "softbounce", "deferred", "delayed", "transient",
    "delivered", "open", "opened", "click", "clicked", "unsubscribe",
}


def record_delivery_event(conn, email: str, event_type: str,
                          note: str = "") -> dict:
    """Idempotently record one provider delivery event for a recipient address.

    Hard bounces and spam complaints route the address into the suppression
    list (reason 'bounce' or 'complaint'), so no future send — manual or
    scheduled — reaches it. Soft/transient events are acknowledged but never
    suppress. Repeated events are harmless: add_suppression is INSERT OR
    IGNORE, so a second identical event adds nothing and simply reports
    already=True. For a hard bounce, matching dispatched ('sent') messages to
    that exact address are moved to 'bounced' for accurate stats, and any
    not-yet-sent drafts to it are skipped; the whole unit commits atomically.
    """
    norm = verify.normalize(email)
    if not norm:
        raise ValueError("a recipient email is required")
    etype = (event_type or "").strip().lower().replace(" ", "_")
    reason = _SUPPRESSING_EVENTS.get(etype)
    if reason is None:
        # Transient or unrecognized: record the signal, suppress nothing.
        log_event(conn, "delivery_event", norm,
                  meta={"event": etype or "unknown", "suppressed": False})
        return {"email": norm, "event": etype, "suppressed": False,
                "reason": None, "already": False}
    with dbmod.atomic(conn):
        emails, _ = suppression_sets(conn)
        already = norm in emails
        add_suppression(conn, email=norm, reason=reason,
                        note=note or f"provider {etype}")
        if reason == "bounce":
            conn.execute(
                "UPDATE messages SET status='bounced', updated_at=? "
                "WHERE status='sent' "
                "AND LOWER(IFNULL(approved_recipient,''))=?",
                (_now_iso(), norm))
        # Stop not-yet-dispatched drafts currently targeting that address.
        conn.execute(
            "UPDATE messages SET status='skipped', updated_at=? "
            "WHERE status IN ('pending_approval','approved','scheduled') "
            "AND EXISTS (SELECT 1 FROM contacts ct WHERE ct.id=messages.contact_id "
            "            AND LOWER(IFNULL(ct.email,''))=?)",
            (_now_iso(), norm))
        log_event(conn, "delivery_event", norm,
                  meta={"event": etype, "reason": reason, "suppressed": True,
                        "already_suppressed": already})
    return {"email": norm, "event": etype, "suppressed": True,
            "reason": reason, "already": already}


def sent_message_to(conn, recipient: str) -> int | None:
    """The id of the most recent message actually dispatched to `recipient`
    (by approved_recipient — the exact address a send covered), or None. Used
    to tie an inbound reply/bounce to one of our outbound messages before
    acting on it; an inbound with no match is left for review."""
    norm = verify.normalize(recipient)
    if not norm:
        return None
    row = conn.execute(
        "SELECT id FROM messages WHERE status IN ('sent','replied','bounced') "
        "AND LOWER(IFNULL(approved_recipient,''))=? "
        "ORDER BY datetime(sent_at) DESC LIMIT 1", (norm,)).fetchone()
    return int(row["id"]) if row else None


def stop_followups_for_recipient(conn, recipient: str) -> dict:
    """A confirmed reply from `recipient`: mark their latest dispatched message
    'replied' and stop any not-yet-sent follow-ups to them (pending/approved/
    scheduled -> skipped). Idempotent: re-running changes nothing once the
    sent row is 'replied' and the drafts are 'skipped'."""
    norm = verify.normalize(recipient)
    if not norm:
        raise ValueError("a recipient email is required")
    with dbmod.atomic(conn):
        row = conn.execute(
            "SELECT id FROM messages WHERE status='sent' "
            "AND LOWER(IFNULL(approved_recipient,''))=? "
            "ORDER BY datetime(sent_at) DESC LIMIT 1", (norm,)).fetchone()
        replied_id = int(row["id"]) if row else None
        if replied_id is not None:
            conn.execute("UPDATE messages SET status='replied', updated_at=? "
                         "WHERE id=? AND status='sent'", (_now_iso(), replied_id))
        cur = conn.execute(
            "UPDATE messages SET status='skipped', updated_at=? "
            "WHERE status IN ('pending_approval','approved','scheduled') "
            "AND EXISTS (SELECT 1 FROM contacts ct WHERE ct.id=messages.contact_id "
            "            AND LOWER(IFNULL(ct.email,''))=?)", (_now_iso(), norm))
        stopped = cur.rowcount
        log_event(conn, "reply_received", norm,
                  meta={"replied_message_id": replied_id,
                        "followups_stopped": stopped})
    return {"recipient": norm, "replied_message_id": replied_id,
            "stopped": stopped}


def stop_followups_for_message(conn, message_id: int) -> dict:
    """A reply matched to an EXACT outbound message: mark that message
    'replied' (if dispatched) and stop not-yet-sent follow-ups to the same
    contact IN THE SAME CAMPAIGN only. Scoped by campaign so a reply to one
    sequence never halts another sequence reaching the same person.
    Idempotent."""
    msg = get_message(conn, message_id)
    if msg is None:
        raise ValueError("message not found")
    with dbmod.atomic(conn):
        cur0 = conn.execute(
            "UPDATE messages SET status='replied', updated_at=? "
            "WHERE id=? AND status='sent'", (_now_iso(), message_id))
        replied = cur0.rowcount == 1
        cur = conn.execute(
            "UPDATE messages SET status='skipped', updated_at=? "
            "WHERE campaign_id=? AND contact_id=? "
            "AND status IN ('pending_approval','approved','scheduled')",
            (_now_iso(), msg["campaign_id"], msg["contact_id"]))
        stopped = cur.rowcount
        log_event(conn, "reply_received", msg.get("approved_recipient") or "",
                  meta={"message_id": message_id,
                        "campaign_id": msg["campaign_id"],
                        "followups_stopped": stopped})
    return {"message_id": message_id, "campaign_id": msg["campaign_id"],
            "replied": replied, "stopped": stopped}


def outbound_candidates(conn, recipient: str) -> dict:
    """Map campaign_id -> latest dispatched message id to `recipient`. Used to
    decide, when an inbound carries no Message-ID, whether an address match is
    unambiguous (exactly one campaign) or must go to review (two or more)."""
    norm = verify.normalize(recipient)
    if not norm:
        return {}
    rows = conn.execute(
        "SELECT campaign_id, id FROM messages "
        "WHERE status IN ('sent','replied','bounced') "
        "AND LOWER(IFNULL(approved_recipient,''))=? "
        "ORDER BY datetime(sent_at) DESC", (norm,)).fetchall()
    out: dict = {}
    for r in rows:
        out.setdefault(r["campaign_id"], int(r["id"]))  # first seen = latest
    return out


def register_inbound(conn, uid: str, kind: str, recipient: str = None,
                     matched_message_id: int = None, action: str = None,
                     detail: str = None) -> bool:
    """Record that one inbound email (identified by `uid`) has been processed.
    Returns True if newly recorded, False if this uid was already seen — the
    idempotency gate that makes reprocessing the same email a no-op."""
    cur = conn.execute(
        "INSERT OR IGNORE INTO inbound_events "
        "(uid, kind, recipient, matched_message_id, action, detail) "
        "VALUES (?,?,?,?,?,?)",
        (uid, kind, (recipient or None), matched_message_id, action, detail))
    # rowcount is the reliable signal for INSERT OR IGNORE: 1 = newly inserted,
    # 0 = a duplicate uid was ignored. (lastrowid can stay non-zero on ignore.)
    newly = cur.rowcount == 1
    dbmod.safe_commit(conn)
    return newly


def list_inbound_events(conn, kind: str | None = None) -> list[dict]:
    if kind:
        rows = conn.execute(
            "SELECT * FROM inbound_events WHERE kind=? "
            "ORDER BY datetime(created_at) DESC", (kind,)).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM inbound_events ORDER BY datetime(created_at) DESC"
        ).fetchall()
    return dbmod.rows_to_list(rows)


def _mark_simulated_sent(conn, message_id: int, evaluated_status: str,
                         evaluated_revision: int, when_iso: str) -> bool:
    """Conditionally mark one evaluated message as simulated-sent.

    The UPDATE re-binds the evaluated status AND revision: if anything
    changed after evaluation (concurrent edit, schedule, dispatch), it
    matches nothing and the caller counts the message as held — a stale
    snapshot can never be marked sent. Blank-evidence rows never reach
    this point: scheduler.evaluate's strip-based check holds them first.
    """
    cur = conn.execute(
        "UPDATE messages SET status='sent', sent_at=?, updated_at=? "
        "WHERE id=? AND status=? AND revision=? "
        "AND approved_at IS NOT NULL",
        (when_iso, _now_iso(), message_id, evaluated_status,
         evaluated_revision),
    )
    return cur.rowcount == 1


def run_send_simulation(conn, campaign_id: int, now: datetime | None = None,
                        send_fn=None, max_send: int | None = None) -> dict:
    """Run a dispatch pass honoring all safeguards.

    When ``send_fn`` is None (the default) nothing goes on the wire — this is
    the labeled simulation. When a ``send_fn(to_email, subject, body,
    from_email, from_name)`` is supplied (live sending), each message that
    passes every gate is actually sent BEFORE it is marked 'sent'; if the send
    raises, the message is held (never marked sent) and counted under
    'send_error'. All policy below is identical in both modes.

    Concurrency: the whole pass runs inside one atomic unit on this
    connection. The candidate snapshot includes approval evidence
    (approved_at), the bound recipient (approved_recipient), and the
    content revision; each marking is a conditional UPDATE re-checked
    against that snapshot, so an edit or schedule change that slips in
    cannot be marked sent (it is counted as held 'stale_state'). New
    suppressions from other connections cannot commit mid-pass: the write
    lock is held for the whole unit.

    Returns which messages were 'sent' and which were held and why.
    """
    from . import timezones
    now = now or datetime.now(timezone.utc)
    with dbmod.atomic(conn):
        # Campaign configuration (limits, quiet hours) is read INSIDE the
        # transaction: the write lock is held for the whole pass, so a
        # concurrent settings change on another connection cannot commit
        # mid-pass (it blocks/busies), and this pass uses one consistent
        # configuration snapshot.
        campaign = get_campaign(conn, campaign_id)
        if not campaign:
            raise KeyError(campaign_id)
        # Daily-limit day boundaries are the campaign zone's calendar days
        # when `now` is aware; a naive injected `now` keeps the old
        # zone-free reading. sent_at rows are stamped under the same clock.
        zone = campaign["timezone"] if "timezone" in campaign.keys() else None
        if now.tzinfo is not None:
            today = timezones.to_zone(now, zone).date().isoformat()
            quiet_tz = zone
        else:
            today = now.date().isoformat()
            quiet_tz = None
        already = conn.execute(
            "SELECT COUNT(*) FROM messages WHERE campaign_id=? AND status='sent' "
            "AND substr(IFNULL(sent_at,''),1,10)=?",
            (campaign_id, today),
        ).fetchone()[0]

        # Snapshot includes the evidence the scheduler requires, plus the
        # rendered subject/body needed to actually transmit in live mode.
        msgs = conn.execute(
            "SELECT m.id, m.status, m.approved_at, m.approved_recipient, "
            "       m.revision, m.scheduled_at, m.subject, m.body, "
            "       ct.email AS email "
            "FROM messages m JOIN contacts ct ON ct.id=m.contact_id "
            "WHERE m.campaign_id=? AND m.status IN "
            "('approved','scheduled','pending_approval')",
            (campaign_id,),
        ).fetchall()
        msgs = [dict(r) for r in msgs]
        sup_emails, sup_domains = suppression_sets(conn)

        decisions = scheduler.evaluate(
            msgs, now=now,
            quiet_start=campaign["quiet_start"], quiet_end=campaign["quiet_end"],
            daily_limit=campaign["daily_limit"], already_sent_today=already,
            suppressed_emails=sup_emails, suppressed_domains=sup_domains,
            tz=quiet_tz, max_send=max_send,
        )
        by_id = {m["id"]: m for m in msgs}
        sent, held = 0, {}
        when_iso = now.replace(microsecond=0).isoformat()
        for d in decisions:
            if not d.sendable:
                held[d.reason] = held.get(d.reason, 0) + 1
                continue
            m = by_id[d.message_id]
            # Recipient binding: the current address must still be the one
            # the reviewer approved for.
            if m.get("approved_recipient") != (m.get("email") or "").strip().lower():
                held["recipient_changed"] = held.get("recipient_changed", 0) + 1
                continue
            # Live mode: actually transmit BEFORE marking sent. A failure
            # holds the message (never marked) and is counted, so a send that
            # didn't happen can never look dispatched. (Network I/O here is
            # done under the pass's write lock; acceptable at low volume, and
            # a background worker will later move sending off this path.)
            if send_fn is not None:
                from . import unsubscribe
                # Every live email carries a one-click opt-out link (compliance).
                body = (m.get("body") or "") + unsubscribe.footer_text(
                    m["approved_recipient"])
                try:
                    send_fn(m["approved_recipient"], m.get("subject") or "",
                            body,
                            campaign.get("from_email"), campaign.get("from_name"),
                            message_id=d.message_id)
                except Exception as e:  # mailer raises MailerError; stay defensive
                    held["send_error"] = held.get("send_error", 0) + 1
                    log_event(conn, "message_send_failed",
                              entity=f"message:{d.message_id}",
                              meta={"error": str(e)[:300]})
                    continue
            if _mark_simulated_sent(conn, d.message_id, m["status"],
                                    m["revision"], when_iso):
                log_event(conn, "message_sent", entity=f"message:{d.message_id}",
                          meta={"simulated": send_fn is None})
                sent += 1
            else:
                held["stale_state"] = held.get("stale_state", 0) + 1
    return {"sent": sent, "held": held, "simulated": send_fn is None}


def sent_today_by_owner(conn, day: str | None = None) -> dict:
    """Count messages marked 'sent' today (UTC calendar day) per campaign
    owner, across ALL of that owner's campaigns.

    The worker uses this as a per-sender-account daily ceiling: each member
    sends from their own default mailbox, so capping by owner keeps one
    mailbox from being pushed past its provider's daily limit (and throttled
    or suspended) no matter how many campaigns it runs. Coarse by design —
    a UTC day, owner-level — it is a safety ceiling on top of each campaign's
    own daily_limit, not a replacement for it."""
    day = day or datetime.now(timezone.utc).date().isoformat()
    rows = conn.execute(
        "SELECT IFNULL(c.owner_email,'') AS owner, COUNT(*) AS n "
        "FROM messages m JOIN campaigns c ON c.id=m.campaign_id "
        "WHERE m.status='sent' AND substr(IFNULL(m.sent_at,''),1,10)=? "
        "GROUP BY IFNULL(c.owner_email,'')",
        (day,),
    ).fetchall()
    return {r["owner"]: int(r["n"]) for r in rows}


# --------------------------------------------------------------------------
# Suppressions
# --------------------------------------------------------------------------

def list_suppressions(conn) -> list[dict]:
    return dbmod.rows_to_list(conn.execute(
        "SELECT * FROM suppressions ORDER BY datetime(created_at) DESC"
    ).fetchall())


def add_suppression(conn, email: str = "", domain: str = "",
                    reason: str = "manual", note: str = "") -> int:
    email = verify.normalize(email) or None
    domain = (domain or "").strip().lower() or None
    if not email and not domain:
        raise ValueError("email or domain required")
    cur = conn.execute(
        "INSERT OR IGNORE INTO suppressions (email,domain,reason,note) VALUES (?,?,?,?)",
        (email, domain, reason, note),
    )
    dbmod.safe_commit(conn)
    if cur.lastrowid:
        log_event(conn, "opt_out" if reason == "opt_out" else "suppression_added",
                  email or domain or "", meta={"reason": reason})
    return int(cur.lastrowid or 0)


def remove_suppression(conn, suppression_id: int) -> None:
    conn.execute("DELETE FROM suppressions WHERE id=?", (suppression_id,))
    dbmod.safe_commit(conn)


def suppression_sets(conn) -> tuple[set[str], set[str]]:
    emails, domains = set(), set()
    for row in conn.execute("SELECT email, domain FROM suppressions"):
        if row["email"]:
            emails.add(row["email"].strip().lower())
        if row["domain"]:
            domains.add(row["domain"].strip().lower())
    return emails, domains


# --------------------------------------------------------------------------
# Meetings
# --------------------------------------------------------------------------

def list_meetings(conn, upcoming_only: bool = False, limit: int = 200) -> list[dict]:
    sql = (
        "SELECT mt.*, ct.first_name, ct.last_name, co.name AS company_name "
        "FROM meetings mt "
        "LEFT JOIN contacts ct ON ct.id=mt.contact_id "
        "LEFT JOIN companies co ON co.id=mt.company_id WHERE 1=1"
    )
    args: list[Any] = []
    if upcoming_only:
        sql += " AND datetime(mt.scheduled_at) >= datetime('now') AND mt.status='scheduled'"
    sql += " ORDER BY datetime(mt.scheduled_at) ASC LIMIT ?"
    args.append(limit)
    return dbmod.rows_to_list(conn.execute(sql, args).fetchall())


def create_meeting(conn, data: dict) -> int:
    contact_id = data.get("contact_id")
    company_id = data.get("company_id")
    if contact_id and not company_id:
        # Derive the company from the contact so dashboard rows join
        # cleanly instead of showing "—" when only a contact was given.
        contact = get_contact(conn, contact_id)
        if contact is None:
            raise ValueError("contact not found")
        company_id = contact.get("company_id")
    cur = conn.execute(
        "INSERT INTO meetings (contact_id,company_id,title,scheduled_at,status,notes)"
        " VALUES (?,?,?,?,?,?)",
        (contact_id, company_id, data.get("title"),
         data["scheduled_at"], data.get("status", "scheduled"), data.get("notes")),
    )
    dbmod.safe_commit(conn)
    mid = int(cur.lastrowid)
    log_event(conn, "meeting_booked", data.get("title", "Meeting"), entity=f"meeting:{mid}")
    return mid


# --------------------------------------------------------------------------
# Dashboard metrics
# --------------------------------------------------------------------------

def dashboard_metrics(conn) -> dict:
    def scalar(sql, args=()):
        return conn.execute(sql, args).fetchone()[0]

    s, a = _scope()                       # for companies/contacts/campaigns
    ms, ma = _scope("cp.owner_email")     # for messages, via their campaign
    companies = scalar("SELECT COUNT(*) FROM companies WHERE 1=1" + s, a)
    contacts = scalar("SELECT COUNT(*) FROM contacts WHERE 1=1" + s, a)
    verified = scalar(
        "SELECT COUNT(*) FROM contacts WHERE email_status='valid'" + s, a)
    campaigns_active = scalar(
        "SELECT COUNT(*) FROM campaigns WHERE status='active'" + s, a)

    # Outreach funnel — real counts from the messages table (scoped to the
    # acting member via each message's campaign).
    def mcount(status):
        return scalar(
            "SELECT COUNT(*) FROM messages m JOIN campaigns cp ON cp.id=m.campaign_id "
            "WHERE m.status=?" + ms, [status, *ma])

    funnel = {
        "pending_approval": mcount("pending_approval"),
        "approved": mcount("approved"),
        "scheduled": mcount("scheduled"),
        "sent": mcount("sent"),
        "replied": mcount("replied"),
        "bounced": mcount("bounced"),
    }
    meetings_upcoming = scalar(
        "SELECT COUNT(*) FROM meetings WHERE datetime(scheduled_at) >= datetime('now') "
        "AND status='scheduled'"
    )
    suppressed = scalar("SELECT COUNT(*) FROM suppressions")

    # Derived rates over TOTAL DISPATCHED (sent + replied + bounced), not the
    # current 'sent' bucket: replied/bounced messages leave 'sent', so dividing
    # by live 'sent' would inflate rates (1 reply of 2 sends would read 100%).
    dispatched = funnel["sent"] + funnel["replied"] + funnel["bounced"]
    reply_rate = round(100.0 * funnel["replied"] / dispatched, 1) if dispatched else 0.0
    bounce_rate = round(100.0 * funnel["bounced"] / dispatched, 1) if dispatched else 0.0

    # 14-day activity series for the sparkline/bars (sent per day).
    es, ea = _scope("actor")
    series = conn.execute(
        "SELECT substr(created_at,1,10) AS day, COUNT(*) AS n FROM events "
        "WHERE type='message_sent' AND datetime(created_at) >= datetime('now','-13 days')"
        + es + " GROUP BY day ORDER BY day", ea
    ).fetchall()
    sent_by_day = {r["day"]: r["n"] for r in series}

    return {
        "companies": companies,
        "contacts": contacts,
        "verified_contacts": verified,
        "campaigns_active": campaigns_active,
        "funnel": funnel,
        "meetings_upcoming": meetings_upcoming,
        "suppressed": suppressed,
        "reply_rate": reply_rate,
        "bounce_rate": bounce_rate,
        "sent_by_day": sent_by_day,
        "notice": "Metrics reflect local synthetic data. No email is actually sent; "
                  "'sent' means a simulated dispatch pass.",
    }
