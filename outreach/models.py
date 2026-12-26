"""Data-access layer: all SQL lives here.

Functions take an open sqlite3 connection as the first argument so they are
easy to unit-test against an in-memory database. Higher layers (api.py,
csv_io.py, seed.py) compose these.
"""
from __future__ import annotations

import json
import hashlib
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any

from . import db as dbmod
from . import mailer, personalize, scheduler, verify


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


def reply_source_condition(alias: str = "") -> str:
    """SQL rule for a sending_domains row that can receive replies: replies
    were turned on (reply_domain set) and the domain is verified or has been
    checked successfully before (a later DNS blip must not stop polling)."""
    p = f"{alias}." if alias else ""
    return (f"{p}reply_domain IS NOT NULL AND {p}reply_domain != '' AND ("
            f"LOWER(IFNULL({p}reply_status,''))='verified' "
            f"OR {p}reply_checked_at IS NOT NULL)")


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


def _log_changes(conn, kind: str, record_id: int, old, new: dict, labels: dict,
                 actor: str | None = None) -> None:
    """Record which fields an edit really changed, by name only, for History."""
    changed = [label for key, label in labels.items()
               if key in new and (old[key] or "") != (new[key] or "")]
    if changed:
        changed = list(dict.fromkeys(changed))
        log_event(conn, f"{kind}_updated", f"{kind.capitalize()} edited: {', '.join(changed)}",
                  entity=f"{kind}:{record_id}", meta={"fields": changed}, actor=actor)


COMPANY_FIELDS = {"name": "name", "domain": "website", "website": "website",
                  "industry": "industry", "size": "size", "location": "location",
                  "lat": "map pin", "lon": "map pin", "signals": "signals", "notes": "notes"}
CONTACT_FIELDS = {"company_id": "company", "first_name": "name", "last_name": "name",
                  "title": "title", "email": "email", "phone": "phone",
                  "linkedin": "LinkedIn", "location": "location",
                  "custom": "custom variables"}
CAMPAIGN_FIELDS = {"name": "name", "from_name": "sender name", "from_email": "sender address",
                   "daily_limit": "daily limit", "quiet_start": "quiet hours",
                   "quiet_end": "quiet hours", "timezone": "time zone",
                   "approval_required": "approval setting"}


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
            "SELECT * FROM companies WHERE id=?" + s,
            [data["id"], *a]).fetchone()
    if existing is None:
        existing = conn.execute(
            "SELECT * FROM companies WHERE name=? AND IFNULL(domain,'')=IFNULL(?, '')" + s,
            [data.get("name"), data.get("domain"), *a],
        ).fetchone()
    fields = (
        data.get("name"), data.get("domain"), data.get("industry"),
        data.get("size"), data.get("location"), data.get("website"),
        dbmod.dump_json(signals), data.get("notes"), data.get("lat"), data.get("lon"),
    )
    if existing:
        cid = existing["id"]
        conn.execute(
            "UPDATE companies SET name=?,domain=?,industry=?,size=?,location=?,"
            "website=?,signals=?,notes=?,lat=?,lon=? WHERE id=?",
            (*fields, cid),
        )
        _log_changes(conn, "company", cid, existing, dict(zip(
            ("name", "domain", "industry", "size", "location", "website", "signals",
             "notes", "lat", "lon"), fields)), COMPANY_FIELDS)
    else:
        cur = conn.execute(
            "INSERT INTO companies (name,domain,industry,size,location,website,"
            "signals,notes,lat,lon,owner_email) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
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

def _decode_custom(value) -> dict:
    if isinstance(value, dict):
        return {str(k): (v if isinstance(v, str) else str(v))
                for k, v in value.items() if isinstance(k, str)}
    data = dbmod.load_json(value, {}) if isinstance(value, str) else {}
    if not isinstance(data, dict):
        return {}
    return {str(k): (v if isinstance(v, str) else "")
            for k, v in data.items() if isinstance(k, str) and isinstance(v, str)}


def _contact_dict(row) -> dict:
    c = dict(row)
    c["custom"] = _decode_custom(c.get("custom"))
    return c


def custom_variable_names(conn) -> list[str]:
    """Every custom variable name used in the acting member's workspace (one
    scoped query, no values)."""
    s, a = _scope()
    names: set[str] = set()
    for row in conn.execute(
            "SELECT custom FROM contacts WHERE 1=1 AND custom<>'{}'" + s, a):
        for name, value in _decode_custom(row["custom"]).items():
            if value.strip():
                names.add(name)
    return sorted(names)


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
    return [_contact_dict(r) for r in conn.execute(sql, args).fetchall()]


def get_contact(conn, contact_id: int) -> dict | None:
    s, a = _scope("ct.owner_email")
    row = conn.execute(
        "SELECT ct.*, co.name AS company_name, co.industry AS company_industry, "
        "co.location AS company_location FROM contacts ct "
        "LEFT JOIN companies co ON co.id = ct.company_id WHERE ct.id=?" + s,
        [contact_id, *a],
    ).fetchone()
    return _contact_dict(row) if row is not None else None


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
            "SELECT * FROM contacts WHERE id=?" + s, [data["id"], *a]).fetchone()
    if existing is None and email:
        existing = conn.execute(
            "SELECT * FROM contacts WHERE email=?" + s, [email, *a]).fetchone()
    custom_json = None
    if "custom" in data:
        old_custom = _decode_custom(existing["custom"]) if existing is not None else {}
        merged = personalize.merge_custom(old_custom, data.get("custom"))
        custom_json = dbmod.dump_json(merged)
    fields = (
        data.get("company_id"), data.get("first_name"), data.get("last_name"),
        data.get("title"), email or None, status, data.get("phone"),
        data.get("linkedin"), data.get("location"),
    )
    if existing:
        cid = existing["id"]
        if custom_json is not None:
            conn.execute(
                "UPDATE contacts SET company_id=?,first_name=?,last_name=?,title=?,"
                "email=?,email_status=?,phone=?,linkedin=?,location=?,custom=? WHERE id=?",
                (*fields, custom_json, cid),
            )
            new_values = dict(zip(
                ("company_id", "first_name", "last_name", "title", "email",
                 "email_status", "phone", "linkedin", "location", "custom"), fields))
            new_values["custom"] = custom_json
            _log_changes(conn, "contact", cid, existing, new_values, CONTACT_FIELDS)
        else:
            conn.execute(
                "UPDATE contacts SET company_id=?,first_name=?,last_name=?,title=?,"
                "email=?,email_status=?,phone=?,linkedin=?,location=? WHERE id=?",
                (*fields, cid),
            )
            _log_changes(conn, "contact", cid, existing, dict(zip(
                ("company_id", "first_name", "last_name", "title", "email", "email_status",
                 "phone", "linkedin", "location"), fields)), CONTACT_FIELDS)
    else:
        cur = conn.execute(
            "INSERT INTO contacts (company_id,first_name,last_name,title,email,"
            "email_status,phone,linkedin,location,custom,owner_email) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (*fields, custom_json or "{}", current_actor()),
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
        (data.get("company_id"), fn, ln or None,     # first_name is NOT NULL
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
    """The given ids that exist and belong to the acting member, in order."""
    s, a = _scope()
    owned = {int(r[0]) for r in conn.execute(
        "SELECT id FROM contacts WHERE 1=1" + s, a).fetchall()}
    return [c for c in dict.fromkeys(int(i) for i in contact_ids) if c in owned]


def add_contacts_to_list(conn, list_id: int, contact_ids) -> int:
    """Add owned contacts to a list (idempotent). Returns how many were newly
    added. Both the list and the contacts must belong to the acting member."""
    if not get_contact_list(conn, list_id):
        raise KeyError(list_id)
    owned = _owned_contact_ids(conn, contact_ids or [])
    if not owned:
        return 0
    already = {int(r[0]) for r in conn.execute(
        "SELECT contact_id FROM contact_list_members WHERE list_id=?",
        (list_id,)).fetchall()}
    new = [c for c in owned if c not in already]
    # ON CONFLICT keeps it idempotent if someone adds the same people meanwhile.
    dbmod.insert_many(conn, "contact_list_members", "list_id, contact_id",
                      [(list_id, c) for c in new],
                      "ON CONFLICT (list_id, contact_id) DO NOTHING")
    dbmod.safe_commit(conn)
    return len(new)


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

# Leaves out emails that were stopped by taking the person out of the campaign.
_NOT_REMOVED = (" AND NOT (messages.status='skipped' AND EXISTS (SELECT 1 FROM campaign_removed g "
                "WHERE g.campaign_id=messages.campaign_id AND g.contact_id=messages.contact_id))")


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
            "SELECT COUNT(*) FROM messages WHERE campaign_id=?" + _NOT_REMOVED, (c["id"],)
        ).fetchone()[0]
        # Outcome breakdown so the campaigns list can show what happened
        # (sent / replied / bounced / still-needs-review …) at a glance.
        stats = {}
        failed = retrying = unconfirmed = 0
        for r in conn.execute(
                "SELECT status, COUNT(*), "
                "SUM(CASE WHEN send_error IS NOT NULL AND send_attempts>=? THEN 1 ELSE 0 END), "
                "SUM(CASE WHEN send_error IS NOT NULL AND send_attempts<? THEN 1 ELSE 0 END), "
                "SUM(CASE WHEN send_error=? THEN 1 ELSE 0 END) "
                "FROM messages WHERE campaign_id=?" + _NOT_REMOVED + " GROUP BY status",
                (MAX_SEND_ATTEMPTS, MAX_SEND_ATTEMPTS, mailer.UNCONFIRMED, c["id"])).fetchall():
            stats[r[0]] = r[1]
            if r[0] in ("approved", "scheduled"):
                failed += r[2] - r[4]
                retrying += r[3]
                unconfirmed += r[4]
        # All are also counted under approved/scheduled above.
        stats.update({k: n for k, n in (("failed", failed), ("retrying", retrying),
                                             ("unconfirmed", unconfirmed)) if n})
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
    old = conn.execute("SELECT * FROM campaigns WHERE id=?", (campaign_id,)).fetchone()
    conn.execute(f"UPDATE campaigns SET {','.join(sets)} WHERE id=?", [*args, campaign_id])
    dbmod.safe_commit(conn)
    if old is None:
        return
    owner = old["owner_email"]          # the worker completes campaigns with no actor
    _log_changes(conn, "campaign", campaign_id, old, data, CAMPAIGN_FIELDS,
                 actor=current_actor() or owner)
    if "status" in data and data["status"] != old["status"]:
        log_event(conn, "campaign_status", f"{old['name']}: {data['status']}",
                  entity=f"campaign:{campaign_id}",
                  meta={"from": old["status"], "to": data["status"]},
                  actor=current_actor() or owner)


def delete_campaign(conn, campaign_id: int) -> None:
    s, a = _scope()
    conn.execute("DELETE FROM campaigns WHERE id=?" + s, [campaign_id, *a])
    dbmod.safe_commit(conn)


def removed_ids(conn, campaign_id: int) -> set[int]:
    return {r[0] for r in conn.execute(
        "SELECT contact_id FROM campaign_removed WHERE campaign_id=?", (campaign_id,)).fetchall()}


def removed_people(conn, campaign_id: int) -> list[dict]:
    s, a = _scope("ct.owner_email")
    return dbmod.rows_to_list(conn.execute(
        "SELECT r.contact_id, r.removed_at, ct.first_name, ct.last_name, ct.email "
        "FROM campaign_removed r JOIN contacts ct ON ct.id=r.contact_id "
        "WHERE r.campaign_id=?" + s + " ORDER BY r.removed_at DESC, r.contact_id",
        [campaign_id, *a]).fetchall())


def _log_membership(conn, type_: str, campaign: dict, contact: dict) -> None:
    name = (f"{contact.get('first_name') or ''} {contact.get('last_name') or ''}".strip()
            or contact.get("email") or "(no name)")
    log_event(conn, type_, entity=f"campaign:{campaign['id']}", meta={"name": name})
    log_event(conn, type_, entity=f"contact:{contact['id']}", meta={"name": campaign["name"]})


def remove_from_campaign(conn, campaign_id: int, contact_id: int) -> int:
    """Take one person out of one campaign. Their unsent emails stop and no
    follow-up is written. The contact, and anything already sent, stay.
    Returns how many unsent emails were stopped."""
    campaign, contact = get_campaign(conn, campaign_id), get_contact(conn, contact_id)
    if not campaign or not contact:
        raise KeyError(contact_id)
    now = _now_iso()
    with dbmod.atomic(conn):
        rows = conn.execute("SELECT id, status FROM messages WHERE campaign_id=? AND contact_id=?",
                            (campaign_id, contact_id)).fetchall()
        listed = conn.execute(
            "SELECT 1 FROM campaign_people WHERE campaign_id=? AND contact_id=?",
            (campaign_id, contact_id)).fetchone()
        if not rows and not listed:
            raise KeyError(contact_id)
        ids = [r["id"] for r in rows if r["status"] in ("pending_approval", "approved", "scheduled")]
        new = conn.execute(
            "INSERT INTO campaign_removed (campaign_id,contact_id,stopped,removed_at) "
            "VALUES (?,?,?,?) ON CONFLICT (campaign_id, contact_id) DO NOTHING",
            (campaign_id, contact_id, dbmod.dump_json(ids), now)).rowcount
        if not new:
            return 0
        conn.execute(
            "UPDATE messages SET status='skipped', scheduled_at=NULL, updated_at=? "
            "WHERE campaign_id=? AND contact_id=? "
            "AND status IN ('pending_approval','approved','scheduled')",
            (now, campaign_id, contact_id))
        conn.execute("DELETE FROM followup_approvals WHERE campaign_id=? AND contact_id=?",
                     (campaign_id, contact_id))
        _log_membership(conn, "campaign_person_removed", campaign, contact)
    return len(ids)


def add_back_to_campaign(conn, campaign_id: int, contact_id: int) -> int:
    """Undo remove_from_campaign. The emails it stopped return to Review, never
    pre-approved. One that may already have gone out stays stopped, as does any
    for a person who has since opted out, replied or bounced."""
    campaign, contact = get_campaign(conn, campaign_id), get_contact(conn, contact_id)
    row = conn.execute("SELECT stopped FROM campaign_removed WHERE campaign_id=? AND contact_id=?",
                       (campaign_id, contact_id)).fetchone()
    if not campaign or not contact or not row:
        raise KeyError(contact_id)
    ids = dbmod.load_json(row["stopped"], [])
    blocked = scheduler.is_suppressed((contact.get("email") or "").strip().lower(),
                                      *suppression_sets(conn, campaign.get("owner_email")))
    restored = 0
    with dbmod.atomic(conn):
        conn.execute("DELETE FROM campaign_removed WHERE campaign_id=? AND contact_id=?",
                     (campaign_id, contact_id))
        if ids and not blocked:
            restored = conn.execute(
                "UPDATE messages SET status='pending_approval', approved_at=NULL, "
                "approved_recipient=NULL, scheduled_at=NULL, revision=revision+1, updated_at=? "
                f"WHERE id IN ({','.join('?' * len(ids))}) AND campaign_id=? AND contact_id=? "
                "AND status='skipped' AND IFNULL(send_error,'')<>? "
                "AND NOT EXISTS (SELECT 1 FROM messages x WHERE x.campaign_id=messages.campaign_id "
                "    AND x.contact_id=messages.contact_id AND x.status IN ('replied','bounced'))",
                [_now_iso(), *ids, campaign_id, contact_id, mailer.UNCONFIRMED]).rowcount
        _log_membership(conn, "campaign_person_added_back", campaign, contact)
    reopen_if_unfinished(conn, campaign_id)
    return max(0, restored)


def set_steps(conn, campaign_id: int, steps: list[dict]) -> None:
    before = [tuple(r) for r in conn.execute(
        "SELECT wait_days, subject, body FROM sequence_steps WHERE campaign_id=? "
        "ORDER BY step_number", (campaign_id,)).fetchall()]
    conn.execute("DELETE FROM sequence_steps WHERE campaign_id=?", (campaign_id,))
    for i, s in enumerate(steps, start=1):
        conn.execute(
            "INSERT INTO sequence_steps (campaign_id,step_number,wait_days,subject,body)"
            " VALUES (?,?,?,?,?)",
            (campaign_id, i, int(s.get("wait_days", 0)),
             s.get("subject", ""), s.get("body", "")),
        )
    dbmod.safe_commit(conn)
    after = [(int(s.get("wait_days", 0)), s.get("subject", ""), s.get("body", ""))
             for s in steps]
    if before and before != after:
        log_event(conn, "campaign_updated", "Campaign edited: email sequence",
                  entity=f"campaign:{campaign_id}", meta={"fields": ["email sequence"]})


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


def _render_step(contact, company, step: dict, sender: str,
                 custom_names=None) -> tuple[str, str, dict]:
    from . import drafter
    rendered = personalize.render_message(
        step["subject"], step["body"],
        personalize.build_context(contact, company, sender, custom_names))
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
    rows = conn.execute(
        "SELECT id,contact_id,subject,body,revision FROM messages "
        "WHERE campaign_id=? AND step_number=? AND status='pending_approval'",
        (campaign_id, step_number)).fetchall()
    if not rows:
        return 0
    contacts = {c["id"]: c for c in list_contacts(conn, limit=100000)}
    companies = _companies_by_id(conn)
    custom_names = custom_variable_names(conn)
    updates = []
    for m in rows:
        ct = contacts.get(m["contact_id"])
        if not ct:
            continue
        company = companies.get(ct.get("company_id"))
        originals = set()
        for name in {sender, (campaign.get("from_name") or "").strip(), ""}:
            subject, signed, raw = _render_step(ct, company, old_step, name, custom_names)
            originals |= {(subject, signed), (subject, raw["body"])}
        if (m["subject"], m["body"]) not in originals:
            continue
        subject, body, _ = _render_step(ct, company, step, sender, custom_names)
        if (subject, body) != (m["subject"], m["body"]):
            updates.append((m["id"], m["revision"], subject, body, _now_iso()))
    # Bound to the revision just read: one edited or approved meanwhile is left.
    changed = dbmod.update_many(
        conn, "UPDATE messages SET subject=v.column3, body=v.column4, "
        "revision=messages.revision+1, updated_at=v.column5 FROM {rows} AS v "
        "WHERE messages.id=CAST(v.column1 AS BIGINT) "
        "AND messages.revision=CAST(v.column2 AS BIGINT) "
        "AND messages.status='pending_approval'", updates)
    dbmod.safe_commit(conn)
    if changed:
        log_event(conn, "messages_refreshed", f"{changed} draft(s) updated to the new template",
                  entity=f"campaign:{campaign_id}", meta={"changed": changed})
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
    if approved_followups_owed(conn, campaign) or campaign_sending_complete(conn, campaign_id):
        return False
    update_campaign(conn, campaign_id, {"status": "active"})
    return True


def _companies_by_id(conn) -> dict[int, dict]:
    s, a = _scope()
    out = {}
    for r in conn.execute("SELECT * FROM companies WHERE 1=1" + s, a).fetchall():
        c = dict(r)
        c["signals"] = dbmod.load_json(c.get("signals"), [])
        out[c["id"]] = c
    return out


def generate_messages(conn, campaign_id: int, contact_ids: list[int] | None = None,
                      step_number: int = 1, use_ai: bool = False,
                      ai_client=None, approvals: dict | None = None,
                      everyone: bool = False) -> dict:
    """Render step-N drafts for the given contacts (or the campaign audience).

    Drafts start in 'pending_approval' (approval-by-default). Contacts that
    are suppressed or lack a usable email are skipped and reported.

    When ``use_ai`` is set AND AI drafting is enabled, each draft's subject and
    body are written by the model (per contact) instead of the token template;
    any single AI failure falls back to the template for that contact so a
    whole batch is never lost. AI-written or not, every draft lands in
    'pending_approval' — nothing is approved or sent here. ``ai_client`` is
    injected by tests.

    ``approvals`` ({contact_id: approval}, from followup_approvals) is passed
    only for follow-ups that are due. A draft whose text and address are exactly
    what the member approved carries that approval; any other waits for review.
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
    elif campaign.get("own_people") and not everyone:
        owned = {int(r[0]) for r in conn.execute(
            "SELECT contact_id FROM campaign_people WHERE campaign_id=?",
            (campaign_id,)).fetchall()}
        contacts = [c for c in list_contacts(conn, limit=100000)
                    if c["id"] in owned]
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

    sup_emails, sup_domains = suppression_sets(conn, campaign.get("owner_email"))
    sender = sender_name_for(conn, campaign)
    # Read once up front: a query per contact makes a few hundred contacts
    # outlast the request.
    companies = _companies_by_id(conn)
    custom_names = custom_variable_names(conn)
    drafted = {r[0] for r in conn.execute(
        "SELECT contact_id FROM messages WHERE campaign_id=? AND step_number=?",
        (campaign_id, step_number)).fetchall()}
    taken_emails = {
        (r[0] or "").strip().lower()
        for r in conn.execute(
            "SELECT ct.email FROM messages m JOIN contacts ct ON ct.id=m.contact_id "
            "WHERE m.campaign_id=? AND m.step_number=? AND ct.email IS NOT NULL "
            "AND TRIM(ct.email)<>''", (campaign_id, step_number)).fetchall()}
    removed = removed_ids(conn, campaign_id)
    taken_emails |= {
        (r[0] or "").strip().lower()
        for r in conn.execute(
            "SELECT ct.email FROM campaign_removed g JOIN contacts ct "
            "ON ct.id=g.contact_id WHERE g.campaign_id=? AND ct.email IS NOT NULL "
            "AND TRIM(ct.email)<>''", (campaign_id,)).fetchall()}
    columns = ("campaign_id,contact_id,step_number,subject,body,token_notes,status,"
               "approved_at,approved_recipient")
    pending: list[tuple] = []
    created, skipped, ai_written, ai_failed = 0, [], 0, 0
    for ct in contacts:
        email = (ct.get("email") or "").strip().lower()
        if ct["id"] in removed:
            skipped.append({"contact_id": ct["id"], "reason": "removed"})
            continue
        if not email:
            skipped.append({"contact_id": ct["id"], "reason": "no_email"})
            continue
        if scheduler.is_suppressed(email, sup_emails, sup_domains):
            skipped.append({"contact_id": ct["id"], "reason": "suppressed"})
            continue
        # Avoid duplicate draft for same (campaign, contact, step).
        if ct["id"] in drafted:
            skipped.append({"contact_id": ct["id"], "reason": "already_exists"})
            continue
        if email in taken_emails:
            skipped.append({"contact_id": ct["id"], "reason": "duplicate_email"})
            continue
        company = companies.get(ct.get("company_id"))
        subject, body, rendered = _render_step(ct, company, step, sender, custom_names)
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
                subject, body = personalize.clean_subject(ai["subject"]), ai["body"]
                note["ai"] = True
                ai_written += 1
            except drafter.DraftError as e:
                note["ai_error"] = str(e)[:200]
                ai_failed += 1
        ok = (approvals or {}).get(ct["id"])
        if ok and (ok["recipient"], ok["text_hash"]) != (email, text_hash(subject, body)):
            ok = None
        pending.append((campaign_id, ct["id"], step_number, subject, body,
                        dbmod.dump_json(note), "approved" if ok else "pending_approval",
                        ok["approved_at"] if ok else None, email if ok else None))
        created += 1
        taken_emails.add(email)
        if ai_on:       # each one cost a model call: keep it even if we are cut off
            dbmod.insert_many(conn, "messages", columns, pending)
            dbmod.safe_commit(conn)
            pending.clear()
    dbmod.insert_many(conn, "messages", columns, pending)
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
    bounced, or been suppressed — and does not already have this step.

    A follow-up the member already approved, with the same text and address, is
    created approved and goes out in the send pass. Every other one lands in
    'pending_approval' and waits in the review queue (the permanent gate).
    Idempotent — generate_messages skips an existing (campaign,contact,step),
    so repeated passes never duplicate a follow-up.
    """
    now = now or datetime.now(timezone.utc)
    campaign = get_campaign(conn, campaign_id)
    if not campaign:
        raise KeyError(campaign_id)
    # A draft written in the same moment its person was removed.
    conn.execute(
        "UPDATE messages SET status='skipped', updated_at=? WHERE campaign_id=? "
        "AND status IN ('pending_approval','approved','scheduled') AND contact_id IN "
        "(SELECT contact_id FROM campaign_removed WHERE campaign_id=?)",
        (_now_iso(), campaign_id, campaign_id))
    dbmod.safe_commit(conn)
    steps = sorted(campaign["steps"], key=lambda s: s["step_number"])
    if len(steps) < 2:
        return {"created": 0, "advanced_steps": 0}
    created, advanced = 0, 0
    for idx in range(1, len(steps)):
        step = steps[idx]
        prev = steps[idx - 1]
        wait = max(0, int(step.get("wait_days") or 0))
        rows = conn.execute(
            "SELECT contact_id, step_number, status, sent_at FROM messages "
            "WHERE campaign_id=?", (campaign_id,)).fetchall()
        # Replied or bounced anywhere in this campaign => stop the sequence.
        stopped = {r["contact_id"] for r in rows if r["status"] in ("replied", "bounced")}
        advanced_to = {r["contact_id"] for r in rows
                       if r["step_number"] == step["step_number"]}
        due_contacts = [
            r["contact_id"] for r in rows
            if r["step_number"] == prev["step_number"] and r["status"] == "sent"
            and r["contact_id"] not in stopped | advanced_to
            and _followup_due(r["sent_at"], now, wait)]
        if due_contacts:
            res = generate_messages(conn, campaign_id, due_contacts,
                                    step_number=step["step_number"], use_ai=use_ai,
                                    approvals=_followup_approvals(
                                        conn, campaign_id, step["step_number"]))
            created += res["created"]
            if res["created"]:
                advanced += 1
    return {"created": created, "advanced_steps": advanced}


def text_hash(subject: str, body: str) -> str:
    return hashlib.sha256(json.dumps([subject, body]).encode("utf-8")).hexdigest()


def _followup_approvals(conn, campaign_id: int, step_number: int) -> dict[int, dict]:
    return {r["contact_id"]: dict(r) for r in conn.execute(
        "SELECT * FROM followup_approvals WHERE campaign_id=? AND step_number=?",
        (campaign_id, step_number)).fetchall()}


def followup_plan(conn, campaign_id: int) -> list[dict]:
    """Every later email each person in the campaign is still in line for, with
    the exact text it will have. ``key`` identifies that text; ``approved`` says
    the member already approved it for this address. ``waiting_review`` means the
    email before them is itself still waiting for review."""
    campaign = get_campaign(conn, campaign_id)
    if not campaign:
        raise KeyError(campaign_id)
    steps = sorted(campaign["steps"], key=lambda s: s["step_number"])
    if len(steps) < 2:
        return []
    last: dict[int, tuple[int, str]] = {}
    stopped = removed_ids(conn, campaign_id)
    for r in conn.execute("SELECT contact_id, step_number, status FROM messages "
                          "WHERE campaign_id=?", (campaign_id,)).fetchall():
        if r["status"] in ("replied", "bounced"):
            stopped.add(r["contact_id"])
        last[r["contact_id"]] = max(last.get(r["contact_id"], (0, "")),
                                    (r["step_number"], r["status"]))
    given = {(r["contact_id"], r["step_number"]): (r["recipient"], r["text_hash"])
             for r in conn.execute("SELECT * FROM followup_approvals WHERE campaign_id=?",
                                   (campaign_id,)).fetchall()}
    blocked = suppression_sets(conn, campaign.get("owner_email"))
    sender = sender_name_for(conn, campaign)
    companies = _companies_by_id(conn)
    custom_names = custom_variable_names(conn)
    out = []
    for ct in list_contacts(conn, limit=100000):
        number, status = last.get(ct["id"], (0, ""))
        email = (ct.get("email") or "").strip().lower()
        if (status not in ("pending_approval", "approved", "scheduled", "sent")
                or ct["id"] in stopped or scheduler.is_suppressed(email, *blocked)):
            continue
        for step in steps:
            if step["step_number"] <= number:
                continue
            subject, body, _ = _render_step(
                ct, companies.get(ct.get("company_id")), step, sender, custom_names)
            key = text_hash(subject, body)
            out.append({
                "contact_id": ct["id"], "step": step["step_number"], "recipient": email,
                "name": f"{ct.get('first_name') or ''} {ct.get('last_name') or ''}".strip(),
                "wait_days": int(step.get("wait_days") or 0), "subject": subject, "body": body,
                "key": key, "approved": given.get((ct["id"], step["step_number"])) == (email, key),
                "waiting_review": status == "pending_approval"})
    return out


def approve_followups(conn, campaign_id: int, items: list[tuple[int, int, str, str]]) -> dict:
    """Approve follow-ups ahead of time: (contact_id, step, recipient, key) as
    the member saw them. One whose text or address is different now is left
    unapproved, so it will wait in Review when it comes due."""
    now = {(p["contact_id"], p["step"]): (p["recipient"], p["key"])
           for p in followup_plan(conn, campaign_id)}
    wanted = list({(c, s): (c, s, (r or "").strip().lower(), k) for c, s, r, k in items}.values())
    ready = [i for i in wanted if now.get(i[:2]) == i[2:]]
    at = _now_iso()
    with dbmod.atomic(conn):
        dbmod.insert_many(
            conn, "followup_approvals",
            "campaign_id,contact_id,step_number,recipient,text_hash,approved_at",
            [(campaign_id, *i, at) for i in ready],
            "ON CONFLICT (campaign_id, contact_id, step_number) DO UPDATE SET "
            "recipient=excluded.recipient, text_hash=excluded.text_hash, "
            "approved_at=excluded.approved_at")
        dbmod.insert_many(
            conn, "events", "type,entity,summary,meta,actor",
            [("followups_approved", f"contact:{c}", "Follow-ups approved", "{}", current_actor())
             for c in dict.fromkeys(i[0] for i in ready)])
        if ready:
            log_event(conn, "followups_approved", f"{len(ready)} follow-up(s) approved",
                      entity=f"campaign:{campaign_id}", meta={"count": len(ready)})
    return {"approved": len(ready), "changed": len(wanted) - len(ready)}


def withdraw_followups(conn, campaign_id: int) -> int:
    """Take back every follow-up approval that hasn't been used yet."""
    n = conn.execute("DELETE FROM followup_approvals WHERE campaign_id=?",
                     (campaign_id,)).rowcount
    dbmod.safe_commit(conn)
    if n:
        log_event(conn, "followups_withdrawn", "Follow-up approvals withdrawn",
                  entity=f"campaign:{campaign_id}", meta={"count": n})
    return max(0, n)


def approved_followups_owed(conn, campaign: dict) -> list[list]:
    """[contact_id, step] of approved follow-ups an active campaign would send."""
    owed = next_followups(conn, [campaign]).get(campaign["id"], {})
    if not owed:
        return []
    return [[r["contact_id"], r["step_number"]] for r in conn.execute(
        "SELECT contact_id, step_number FROM followup_approvals WHERE campaign_id=? "
        "ORDER BY contact_id, step_number", (campaign["id"],)).fetchall()
        if owed.get(r["contact_id"], {}).get("step") == r["step_number"]]


def next_followups(conn, campaigns: list[dict]) -> dict[int, dict[int, dict]]:
    """Who is still owed the next step of each sequence, and when its draft is
    due: {campaign_id: {contact_id: {"step", "due_at"}}}. Same people the
    worker will draft for, so what members see is what happens. Anyone who
    replied, bounced or opted out is left out. ``due_at`` is None when the send
    time can't be read."""
    from datetime import timedelta
    if not campaigns:
        return {}
    marks = ",".join("?" * len(campaigns))
    rows = conn.execute(
        "SELECT m.campaign_id, m.contact_id, m.sent_at, n.step_number, n.wait_days, ct.email "
        "FROM messages m JOIN contacts ct ON ct.id=m.contact_id "
        "JOIN sequence_steps n ON n.campaign_id=m.campaign_id AND n.step_number="
        "    (SELECT MIN(x.step_number) FROM sequence_steps x "
        "     WHERE x.campaign_id=m.campaign_id AND x.step_number>m.step_number) "
        f"WHERE m.campaign_id IN ({marks}) AND m.status='sent' "
        "AND NOT EXISTS (SELECT 1 FROM messages r WHERE r.campaign_id=m.campaign_id "
        "    AND r.contact_id=m.contact_id AND r.status IN ('replied','bounced')) "
        "AND NOT EXISTS (SELECT 1 FROM campaign_removed g WHERE g.campaign_id=m.campaign_id "
        "    AND g.contact_id=m.contact_id) "
        "AND NOT EXISTS (SELECT 1 FROM messages d WHERE d.campaign_id=m.campaign_id "
        "    AND d.contact_id=m.contact_id AND d.step_number=n.step_number)",
        [c["id"] for c in campaigns]).fetchall()
    owner = {c["id"]: c.get("owner_email") for c in campaigns}
    blocked: dict = {}
    out: dict[int, dict[int, dict]] = {}
    for r in rows:
        o = owner[r["campaign_id"]]
        if o not in blocked:
            blocked[o] = suppression_sets(conn, o)
        if scheduler.is_suppressed(r["email"], *blocked[o]):
            continue
        try:
            due = (_as_naive_utc(datetime.fromisoformat(r["sent_at"].strip()))
                   + timedelta(days=max(0, int(r["wait_days"] or 0))))
            due_at = due.replace(microsecond=0).isoformat() + "+00:00"
        except (AttributeError, ValueError):
            due_at = None
        out.setdefault(r["campaign_id"], {})[r["contact_id"]] = {
            "step": r["step_number"], "due_at": due_at}
    return out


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
    if campaign.get("own_people"):
        # A person who can never be drafted (no usable email, suppressed) must
        # not keep the campaign open forever.
        pending_people = conn.execute(
            "SELECT ct.email FROM campaign_people p "
            "JOIN contacts ct ON ct.id=p.contact_id "
            "WHERE p.campaign_id=? "
            "AND NOT EXISTS (SELECT 1 FROM messages m WHERE m.campaign_id=p.campaign_id "
            "  AND m.contact_id=p.contact_id) "
            "AND NOT EXISTS (SELECT 1 FROM campaign_removed g WHERE g.campaign_id=p.campaign_id "
            "  AND g.contact_id=p.contact_id)", (campaign_id,)).fetchall()
        if pending_people:
            blocked = suppression_sets(conn, campaign.get("owner_email"))
            for row in pending_people:
                email = (row[0] or "").strip().lower()
                if not email:
                    continue
                if scheduler.is_suppressed(email, *blocked):
                    continue
                return False
    return not next_followups(conn, [campaign])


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
        s, a = _scope()
        row = conn.execute(
            "SELECT id FROM contacts WHERE email IS NOT NULL AND email<>''" + s +
            " ORDER BY id LIMIT 1", a).fetchone()
        if row is None:
            raise ValueError("no contact with an email to preview")
        contact_id = int(row["id"])
    ct = get_contact(conn, contact_id)
    if ct is None:
        raise ValueError("contact not found")
    company = get_company(conn, ct["company_id"]) if ct.get("company_id") else None
    sender = sender_name_for(conn, campaign)
    custom_names = custom_variable_names(conn)
    subject, body_text, rendered = _render_step(ct, company, step, sender, custom_names)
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


def _campaign_member_ids(conn, campaign_id: int) -> set[int]:
    """Everyone in a campaign: campaign_people plus contacts with messages in
    it (campaign_removed rows are filtered where needed)."""
    rows = conn.execute(
        "SELECT contact_id FROM campaign_people WHERE campaign_id=? "
        "UNION SELECT contact_id FROM messages WHERE campaign_id=?",
        (campaign_id, campaign_id)).fetchall()
    return {int(r[0]) for r in rows}


def campaign_people_overview(conn, campaign: dict) -> dict:
    """The campaign's people list and the variables available for templates."""
    campaign_id = campaign["id"]
    s, a = _scope("ct.owner_email")
    rows = conn.execute(
        "SELECT ct.id AS contact_id, ct.first_name, ct.last_name, ct.email, "
        "ct.email_status, ct.title, ct.phone, ct.linkedin, ct.location, ct.custom, "
        "co.name AS company_name, co.industry AS company_industry, "
        "co.location AS company_location, co.website AS company_website, "
        "co.domain AS company_domain, cp.added_at, "
        "CASE WHEN EXISTS (SELECT 1 FROM messages m WHERE m.campaign_id=? "
        "  AND m.contact_id=ct.id) THEN 1 ELSE 0 END AS drafted "
        "FROM contacts ct LEFT JOIN companies co ON co.id=ct.company_id "
        "LEFT JOIN campaign_people cp ON cp.campaign_id=? AND cp.contact_id=ct.id "
        "WHERE (cp.contact_id IS NOT NULL OR EXISTS (SELECT 1 FROM messages m "
        "  WHERE m.campaign_id=? AND m.contact_id=ct.id)) "
        "AND NOT EXISTS (SELECT 1 FROM campaign_removed r WHERE r.campaign_id=? "
        "  AND r.contact_id=ct.id)" + s + " ORDER BY ct.id",
        [campaign_id, campaign_id, campaign_id, campaign_id, *a]).fetchall()
    people = []
    custom_by_contact = []
    for r in rows:
        people.append({
            "contact_id": int(r["contact_id"]),
            "first_name": r["first_name"] or "",
            "last_name": r["last_name"] or "",
            "email": r["email"] or "",
            "email_status": r["email_status"] or "unverified",
            "company_name": r["company_name"] or "",
            "added_at": r["added_at"],
            "drafted": bool(r["drafted"]),
        })
        custom_by_contact.append(_decode_custom(r["custom"]))
    total = len(rows)

    def _s(v):
        return (v or "").strip() if isinstance(v, str) else ""

    builtins = [
        ("first_name", "First name", lambda r: _s(r["first_name"])),
        ("last_name", "Last name", lambda r: _s(r["last_name"])),
        ("full_name", "Full name",
         lambda r: (_s(r["first_name"]) + " " + _s(r["last_name"])).strip()),
        ("title", "Job title", lambda r: _s(r["title"])),
        ("company", "Company", lambda r: _s(r["company_name"])),
        ("industry", "Industry", lambda r: _s(r["company_industry"])),
        ("location", "Location",
         lambda r: _s(r["location"]) or _s(r["company_location"])),
        ("email", "Email", lambda r: _s(r["email"])),
        ("phone", "Phone", lambda r: _s(r["phone"])),
        ("linkedin", "LinkedIn", lambda r: _s(r["linkedin"])),
        ("website", "Website",
         lambda r: _s(r["company_website"]) or _s(r["company_domain"])),
    ]
    variables = [{"name": name, "label": label, "builtin": True,
                  "filled": sum(1 for r in rows if fn(r))}
                 for name, label, fn in builtins]
    variables.append({"name": "sender_name", "label": "Your name",
                      "builtin": True, "filled": total})
    for name in custom_variable_names(conn):
        variables.append({
            "name": name, "label": name, "builtin": False,
            "filled": sum(1 for d in custom_by_contact if _s(d.get(name))),
        })
    return {
        "own_people": bool(campaign.get("own_people")),
        "total": total,
        "people": people,
        "variables": variables,
    }


def preview_unsaved_message(conn, campaign_id: int, subject_tpl: str,
                            body_tpl: str, contact_id: int | None = None) -> dict:
    """Render unsaved subject/body text for one person in a campaign, or a
    sample person when the campaign has nobody. Never writes anything."""
    campaign = get_campaign(conn, campaign_id)
    if not campaign:
        raise KeyError(campaign_id)
    if contact_id is not None:
        ct = get_contact(conn, contact_id)
        if not ct or contact_id not in _campaign_member_ids(conn, campaign_id) \
                or contact_id in removed_ids(conn, campaign_id):
            raise KeyError(contact_id)
        company = get_company(conn, ct["company_id"]) if ct.get("company_id") else None
    else:
        rows = conn.execute(
            "SELECT ct.id FROM contacts ct WHERE ct.email IS NOT NULL AND ct.email<>'' "
            "AND NOT EXISTS (SELECT 1 FROM campaign_removed r WHERE r.campaign_id=? "
            "  AND r.contact_id=ct.id) AND ("
            "  EXISTS (SELECT 1 FROM campaign_people p WHERE p.campaign_id=? "
            "    AND p.contact_id=ct.id) OR EXISTS (SELECT 1 FROM messages m "
            "    WHERE m.campaign_id=? AND m.contact_id=ct.id))" + _scope("ct.owner_email")[0] +
            " ORDER BY ct.id LIMIT 1",
            [campaign_id, campaign_id, campaign_id, *_scope("ct.owner_email")[1]]).fetchone()
        if rows is not None:
            ct = get_contact(conn, int(rows[0]))
            company = get_company(conn, ct["company_id"]) if ct and ct.get("company_id") else None
        else:
            ct = {"first_name": "Alex", "last_name": "Rivera",
                  "title": "Operations Manager", "email": "alex@example.com",
                  "phone": "", "linkedin": "", "location": "", "custom": {}}
            company = {"name": "Acme", "industry": "Business services",
                       "website": "acme.example"}
    sender = sender_name_for(conn, campaign)
    custom_names = custom_variable_names(conn)
    subject, body, rendered = _render_step(
        ct, company, {"subject": subject_tpl, "body": body_tpl}, sender, custom_names)
    return {
        "subject": subject,
        "body": body,
        "missing": rendered["missing_tokens"],
        "unknown": rendered["unknown_tokens"],
        "contact_name": f"{ct.get('first_name') or ''} {ct.get('last_name') or ''}".strip(),
        "email": ct.get("email") or "",
    }


# ---- adding people straight to a campaign ---------------------------------

_ADD_BUILTIN_FIELDS = (
    "first_name", "last_name", "full_name", "title", "company_name",
    "company_website", "company_industry", "phone", "linkedin", "location",
)
_ADD_SKIP_KEYS = ("duplicate", "missing", "invalid", "opted_out", "removed",
                  "other_campaign", "too_long", "not_found")


def _derive_domain(website: str) -> str:
    s = (website or "").strip()
    if not s:
        return ""
    from urllib.parse import urlparse
    if "://" not in s:
        s = "//" + s
    try:
        host = (urlparse(s).hostname or "").strip().lower().strip(".")
    except ValueError:
        host = ""
    if host.startswith("www."):
        host = host[4:]
    return host


def _split_full_name(full: str) -> tuple[str, str]:
    parts = (full or "").strip().split(None, 1)
    if not parts:
        return "", ""
    return parts[0], (parts[1].strip() if len(parts) > 1 else "")


def add_people_to_campaign(conn, campaign_id: int, *, rows=None, contact_ids=None,
                           skip_other_campaigns: bool = True,
                           dry_run: bool = False, variables=None,
                           source: str = "csv") -> dict:
    """The one adding path for text, contact ids and CSV rows.

    Rules are applied per row in order: email validation, duplicate-first-wins,
    suppression, campaign removal, already in this campaign, another campaign,
    then add. Everything happens in one transaction with batched reads/writes.
    ``source`` labels problem text: "csv" (Row N), "line" (Line N), or
    "contact_ids" (no row prefix). Contact-id entries never get a row prefix.
    """
    campaign = get_campaign(conn, campaign_id)
    if not campaign:
        raise KeyError(campaign_id)
    entries: list[dict] = []
    for i, row in enumerate(rows or [], start=1):
        e = dict(row)
        e.setdefault("row", i)
        entries.append(e)
    if contact_ids is not None:
        ids = [int(i) for i in contact_ids]
        found: dict[int, dict] = {}
        s, a = _scope("owner_email")
        for part in dbmod._chunks(ids):
            marks = ",".join("?" * len(part))
            for r in conn.execute(
                    "SELECT * FROM contacts WHERE id IN (" + marks + ")" + s,
                    [*part, *a]).fetchall():
                found[int(r["id"])] = _contact_dict(r)
        for i, cid in enumerate(ids, start=1):
            if cid in found:
                entries.append({"row": i, "contact_id": cid,
                                "email": found[cid].get("email") or "",
                                "_contact_id_only": True,
                                "_from_contact_ids": True})
            else:
                entries.append({"row": i, "_not_found": cid, "email": "",
                                "_from_contact_ids": True})
    rows_total = len(entries)
    skipped = {k: 0 for k in _ADD_SKIP_KEYS}
    problems: list[dict] = []
    problems_total = 0
    duplicates_out: list[dict] = []
    dup_groups: dict[str, dict] = {}
    variables_seen: list[str] = []
    for name in variables or []:
        if isinstance(name, str) and name and name not in variables_seen:
            variables_seen.append(name)

    def problem(row, email, reason, text):
        nonlocal problems_total
        problems_total += 1
        if len(problems) < 200:
            problems.append({"row": int(row), "email": email or "",
                             "reason": reason, "text": text})

    def pfx(e) -> str:
        if e.get("_from_contact_ids") or source == "contact_ids":
            return ""
        word = "Line" if source == "line" else "Row"
        return f"{word} {int(e.get('row') or 1)}: "

    # Pass 1: row-level email checks + duplicate grouping (first row wins).
    first_entries: list[dict] = []
    by_email: dict[str, dict] = {}
    for e in entries:
        row_no = int(e.get("row") or 1)
        if e.get("_parse_error"):
            skipped["invalid"] += 1
            problem(row_no, "", "invalid",
                    f"Row {row_no}: could not be read as a CSV row.")
            continue
        if "_not_found" in e:
            skipped["not_found"] += 1
            problem(row_no, "", "not_found",
                    f"Contact {e['_not_found']} was not found.")
            continue
        raw_email = e.get("email")
        email = verify.normalize(raw_email if isinstance(raw_email, str) else "")
        if not email:
            skipped["missing"] += 1
            problem(row_no, "", "missing",
                    pfx(e) + "no email address found.")
            continue
        if len(email) > 254 or verify.classify(email).status == "invalid":
            skipped["invalid"] += 1
            problem(row_no, email, "invalid",
                    pfx(e) + f"“{email}” is not a valid email address.")
            continue
        e["_email"] = email
        if not isinstance(e.get("custom"), dict):
            e["custom"] = {}
        # keep custom names from every row, including duplicates
        for name in e["custom"]:
            if isinstance(name, str) and name and name not in variables_seen:
                variables_seen.append(name)
        if email in by_email:
            kept = by_email[email]
            skipped["duplicate"] += 1
            group = dup_groups.setdefault(email, {
                "email": email, "kept_row": int(kept.get("row") or 1), "rows": []})
            group["rows"].append(row_no)
            # Later duplicate rows only fill blanks on the first row.
            for f in _ADD_BUILTIN_FIELDS:
                old = kept.get(f)
                new = e.get(f)
                if (old is None or str(old).strip() == "") and \
                        new is not None and str(new).strip() != "":
                    kept[f] = new
            oldc = kept.setdefault("custom", {})
            for name, value in (e.get("custom") or {}).items():
                if not isinstance(value, str) or not value.strip():
                    continue
                if not oldc.get(name):
                    oldc[name] = value
            continue
        e.setdefault("custom", {})
        if not isinstance(e.get("custom"), dict):
            e["custom"] = {}
        by_email[email] = e
        first_entries.append(e)
    for e in first_entries:
        if e["_email"] in dup_groups and dup_groups[e["_email"]] not in duplicates_out:
            if len(duplicates_out) < 200:
                duplicates_out.append(dup_groups[e["_email"]])

    def entry_too_long(e) -> str | None:
        for f in _ADD_BUILTIN_FIELDS:
            v = e.get(f)
            if isinstance(v, str) and len(v.strip()) > 500:
                return f"{f.replace('_', ' ')} is longer than 500 characters"
        custom = e.get("custom") or {}
        for name, value in custom.items():
            if isinstance(value, str) and len(value) > 2000:
                return f"custom variable “{name}” is longer than 2000 characters"
        if len([k for k, v in custom.items()
                if isinstance(v, str) and v.strip()]) > 100:
            return "more than 100 custom variables on one contact"
        return None

    # Drop rows that fail length/limit checks before touching contacts.
    ready: list[dict] = []
    for e in first_entries:
        why = entry_too_long(e)
        if why:
            skipped["too_long"] += 1
            problem(e["row"], e["_email"], "too_long",
                    pfx(e) + f"{why}.")
            continue
        ready.append(e)

    # Batch reads.
    email_list = [e["_email"] for e in ready]
    existing_contacts: dict[str, dict] = {}
    s, a = _scope("owner_email")
    for part in dbmod._chunks(email_list):
        marks = ",".join("?" * len(part))
        for r in conn.execute(
                "SELECT * FROM contacts WHERE LOWER(email) IN (" + marks + ")" + s,
                [*part, *a]).fetchall():
            existing_contacts.setdefault(
                (r["email"] or "").strip().lower(), _contact_dict(r))
    companies = {}
    sc, ac = _scope("owner_email")
    existing_companies: dict[int, dict] = {}
    company_by_name: dict[str, dict] = {}
    company_by_domain: dict[str, dict] = {}
    for r in conn.execute(
            "SELECT id,name,domain,website,industry FROM companies WHERE 1=1" + sc,
            ac).fetchall():
        c = {"id": int(r["id"]), "name": r["name"] or "",
             "domain": r["domain"] or "", "website": r["website"] or "",
             "industry": r["industry"] or "", "_new": False}
        existing_companies[c["id"]] = c
        companies[c["id"]] = c
        if c["name"].strip():
            company_by_name.setdefault(c["name"].strip().lower(), c)
        if c["domain"].strip():
            company_by_domain.setdefault(c["domain"].strip().lower(), c)
    removed = removed_ids(conn, campaign_id)
    current_members = _campaign_member_ids(conn, campaign_id)
    other_ids: set[int] = set()
    if skip_other_campaigns:
        osc, oa = _scope("c.owner_email")
        other_pairs = set()
        for r in conn.execute(
                "SELECT cp.contact_id, cp.campaign_id FROM campaign_people cp "
                "JOIN campaigns c ON c.id=cp.campaign_id WHERE c.id<>?" + osc,
                [campaign_id, *oa]).fetchall():
            other_pairs.add((int(r[0]), int(r[1])))
        for r in conn.execute(
                "SELECT DISTINCT m.contact_id, m.campaign_id FROM messages m "
                "JOIN campaigns c ON c.id=m.campaign_id WHERE c.id<>?" + osc,
                [campaign_id, *oa]).fetchall():
            other_pairs.add((int(r[0]), int(r[1])))
        removed_pairs = {(int(r[0]), int(r[1])) for r in conn.execute(
            "SELECT r.contact_id, r.campaign_id FROM campaign_removed r "
            "JOIN campaigns c ON c.id=r.campaign_id WHERE c.id<>?" + osc,
            [campaign_id, *oa]).fetchall()}
        other_ids = {cid for cid, camp in other_pairs if (cid, camp) not in removed_pairs}
    sup_emails, sup_domains = suppression_sets(conn, campaign.get("owner_email"))
    now_iso = _now_iso()
    next_company_id = -1
    new_companies: list[dict] = []
    dirty_companies: set[int] = set()
    contact_updates: dict[int, dict] = {}
    new_contacts: list[dict] = []
    added_existing_ids: list[int] = []
    added_new_refs: list[dict] = []
    added_names: list[str] = []
    added_count = new_contact_count = updated_contact_count = 0
    already_in_campaign = 0

    def resolve_company(e: dict, existing_contact: dict | None) -> int | None:
        nonlocal next_company_id
        name = str(e.get("company_name") or "").strip()
        website = str(e.get("company_website") or "").strip()
        industry = str(e.get("company_industry") or "").strip()
        domain = _derive_domain(website)
        if not (name or website):
            return (existing_contact or {}).get("company_id")
        comp = company_by_name.get(name.lower()) if name else None
        if comp is None and domain:
            comp = company_by_domain.get(domain)
        if comp is None:
            comp = {"id": next_company_id, "name": name or domain or website,
                    "domain": domain or "", "website": website or "",
                    "industry": industry or "", "_new": True}
            next_company_id -= 1
            new_companies.append(comp)
            companies[comp["id"]] = comp
            if comp["name"]:
                company_by_name.setdefault(comp["name"].strip().lower(), comp)
            if comp["domain"]:
                company_by_domain.setdefault(comp["domain"].strip().lower(), comp)
            return comp["id"]
        changed = False
        if website and not (comp.get("website") or "").strip():
            comp["website"] = website
            changed = True
        if domain and not (comp.get("domain") or "").strip():
            comp["domain"] = domain
            changed = True
        if industry and not (comp.get("industry") or "").strip():
            comp["industry"] = industry
            changed = True
        if changed and not comp.get("_new"):
            dirty_companies.add(comp["id"])
        if comp.get("domain"):
            company_by_domain.setdefault(comp["domain"].strip().lower(), comp)
        return comp["id"]

    def apply_contact(e: dict, old: dict | None):
        nonlocal new_contact_count, updated_contact_count
        email = e["_email"]
        def clean(field):
            v = e.get(field)
            return str(v).strip() if isinstance(v, str) else ""
        first_in = clean("first_name")
        last_in = clean("last_name")
        full_in = clean("full_name")
        full_first, full_last = _split_full_name(full_in)
        company_id = resolve_company(e, old)
        def pick(incoming, old_key):
            oldv = (old or {}).get(old_key)
            if incoming:
                return incoming
            return oldv
        if old is None:
            first = first_in or full_first or ""
            last = last_in or full_last or None
            title = clean("title") or None
            phone = clean("phone") or None
            linkedin = clean("linkedin") or None
            location = clean("location") or None
            status = verify.classify(email).status
            custom = {k: str(v).strip() for k, v in (e.get("custom") or {}).items()
                      if isinstance(k, str) and isinstance(v, str) and v.strip()}
            rec = {"_email": email, "company_id": company_id,
                   "first_name": first, "last_name": last, "title": title,
                   "email": email, "email_status": status, "phone": phone,
                   "linkedin": linkedin, "location": location,
                   "custom_json": dbmod.dump_json(custom)}
            new_contacts.append(rec)
            new_contact_count += 1
            return rec
        old_first = old.get("first_name") or ""
        old_last = old.get("last_name")
        first = first_in if first_in else (full_first if not old_first.strip() and full_first
                                           else old_first)
        if not first and not old_first:
            first = ""
        last = last_in if last_in else (
            full_last if not (old_last or "").strip() and full_last else old_last)
        title = clean("title") or old.get("title")
        phone = clean("phone") or old.get("phone")
        linkedin = clean("linkedin") or old.get("linkedin")
        location = clean("location") or old.get("location")
        old_custom = _decode_custom(old.get("custom"))
        merged_custom = dict(old_custom)
        for k, v in (e.get("custom") or {}).items():
            if isinstance(k, str) and isinstance(v, str) and v.strip():
                merged_custom[k] = v.strip()
        if len(merged_custom) > 100:
            return None
        new_rec = {
            "id": int(old["id"]),
            "company_id": company_id if company_id is not None else old.get("company_id"),
            "first_name": first, "last_name": last, "title": title,
            "phone": phone, "linkedin": linkedin, "location": location,
            "custom_json": dbmod.dump_json(merged_custom),
            "_custom_changed": merged_custom != old_custom,
        }
        changed = (
            new_rec["company_id"] != old.get("company_id") or
            new_rec["first_name"] != (old.get("first_name") or "") or
            new_rec["last_name"] != old.get("last_name") or
            new_rec["title"] != old.get("title") or
            new_rec["phone"] != old.get("phone") or
            new_rec["linkedin"] != old.get("linkedin") or
            new_rec["location"] != old.get("location") or
            new_rec["_custom_changed"])
        if changed:
            contact_updates[new_rec["id"]] = new_rec
            updated_contact_count += 1
        return new_rec

    for e in ready:
        email = e["_email"]
        old = existing_contacts.get(email)
        if scheduler.is_suppressed(email, sup_emails, sup_domains):
            skipped["opted_out"] += 1
            problem(e["row"], email, "opted_out",
                    pfx(e) + f"{email} is on the do-not-email list.")
            continue
        # More than 100 custom variables after merging existing ones.
        if old is not None:
            merged_names = set(_decode_custom(old.get("custom")))
            merged_names |= {k for k, v in (e.get("custom") or {}).items()
                             if isinstance(k, str) and isinstance(v, str) and v.strip()}
            if len(merged_names) > 100:
                skipped["too_long"] += 1
                problem(e["row"], email, "too_long",
                        pfx(e) + "more than 100 custom variables on one contact.")
                continue
        if old is not None and int(old["id"]) in removed:
            skipped["removed"] += 1
            problem(e["row"], email, "removed",
                    pfx(e) + f"{email} was removed from this campaign; "
                    "new details were saved but they were not added back.")
            apply_contact(e, old)
            continue
        if old is not None and int(old["id"]) in current_members:
            already_in_campaign += 1
            apply_contact(e, old)
            continue
        if skip_other_campaigns and old is not None and int(old["id"]) in other_ids:
            skipped["other_campaign"] += 1
            problem(e["row"], email, "other_campaign",
                    pfx(e) + f"{email} is already in another campaign.")
            continue
        # Add to this campaign.
        rec = apply_contact(e, old)
        if old is not None and rec is None:
            skipped["too_long"] += 1
            problem(e["row"], email, "too_long",
                    pfx(e) + "more than 100 custom variables on one contact.")
            continue
        added_count += 1
        name = ""
        if old is not None:
            added_existing_ids.append(int(old["id"]))
            name = f"{old.get('first_name') or ''} {old.get('last_name') or ''}".strip() \
                or email
        else:
            added_new_refs.append(rec)
            name = f"{rec.get('first_name') or ''} {rec.get('last_name') or ''}".strip() \
                or email
        added_names.append(name)

    if not dry_run:
        with dbmod.atomic(conn):
            company_id_map: dict[int, int] = {}
            if new_companies:
                dbmod.insert_many(
                    conn, "companies", "name,domain,website,industry,signals,owner_email",
                    [(c["name"], c["domain"] or None, c["website"] or None,
                      c["industry"] or None, "[]", current_actor())
                     for c in new_companies])
                sc2, ac2 = _scope("owner_email")
                found_companies = conn.execute(
                    "SELECT id,name,domain FROM companies WHERE 1=1" + sc2,
                    ac2).fetchall()
                by_name2, by_domain2 = {}, {}
                for r in found_companies:
                    if (r["name"] or "").strip():
                        by_name2.setdefault(r["name"].strip().lower(), int(r["id"]))
                    if (r["domain"] or "").strip():
                        by_domain2.setdefault(r["domain"].strip().lower(), int(r["id"]))
                for c in new_companies:
                    real = by_name2.get((c["name"] or "").strip().lower())
                    if real is None and c["domain"]:
                        real = by_domain2.get(c["domain"].strip().lower())
                    if real is not None:
                        company_id_map[c["id"]] = real
            if dirty_companies:
                rows_upd = []
                for cid in dirty_companies:
                    c = existing_companies[cid]
                    rows_upd.append((cid, c["domain"] or None, c["website"] or None,
                                     c["industry"] or None))
                dbmod.update_many(
                    conn,
                    "UPDATE companies SET domain=v.column2, website=v.column3, "
                    "industry=v.column4 FROM {rows} AS v "
                    "WHERE companies.id=CAST(v.column1 AS BIGINT)",
                    rows_upd)
            def real_cid(value):
                if value is None:
                    return None
                if value in company_id_map:
                    return company_id_map[value]
                if value < 0:
                    return None
                return value
            if contact_updates:
                rows_upd = []
                for cid, r in contact_updates.items():
                    rows_upd.append((
                        cid, real_cid(r["company_id"]), r["first_name"],
                        r["last_name"], r["title"], r["phone"], r["linkedin"],
                        r["location"], r["custom_json"]))
                dbmod.update_many(
                    conn,
                    "UPDATE contacts SET company_id=CAST(v.column2 AS BIGINT), "
                    "first_name=v.column3, last_name=v.column4, title=v.column5, "
                    "phone=v.column6, linkedin=v.column7, location=v.column8, "
                    "custom=v.column9 FROM {rows} AS v "
                    "WHERE contacts.id=CAST(v.column1 AS BIGINT)",
                    rows_upd)
            new_contact_ids: dict[str, int] = {}
            if new_contacts:
                dbmod.insert_many(
                    conn, "contacts",
                    "company_id,first_name,last_name,title,email,email_status,"
                    "phone,linkedin,location,custom,owner_email",
                    [(real_cid(c["company_id"]), c["first_name"], c["last_name"],
                      c["title"], c["email"], c["email_status"], c["phone"],
                      c["linkedin"], c["location"], c["custom_json"],
                      current_actor()) for c in new_contacts])
                lookup_emails = [c["_email"] for c in new_contacts]
                s3, a3 = _scope("owner_email")
                for part in dbmod._chunks(lookup_emails):
                    marks = ",".join("?" * len(part))
                    for r in conn.execute(
                            "SELECT id,email FROM contacts WHERE LOWER(email) IN ("
                            + marks + ")" + s3, [*part, *a3]).fetchall():
                        new_contact_ids[(r["email"] or "").strip().lower()] = int(r["id"])
            added_ids: list[int] = list(added_existing_ids)
            for ref in added_new_refs:
                rid = new_contact_ids.get(ref["_email"])
                if rid is not None:
                    added_ids.append(rid)
            if added_ids:
                dbmod.insert_many(
                    conn, "campaign_people", "campaign_id,contact_id,added_at",
                    [(campaign_id, cid, now_iso) for cid in dict.fromkeys(added_ids)],
                    "ON CONFLICT (campaign_id, contact_id) DO NOTHING")
                conn.execute("UPDATE campaigns SET own_people=1 WHERE id=?",
                             (campaign_id,))
            if added_count:
                log_event(
                    conn, "campaign_people_added",
                    f"Added {added_count} people to {campaign.get('name') or 'the campaign'}",
                    entity=f"campaign:{campaign_id}",
                    meta={"count": added_count, "names": added_names[:200]})

    return {
        "dry_run": bool(dry_run),
        "rows": rows_total,
        "added": added_count,
        "new_contacts": new_contact_count,
        "updated_contacts": updated_contact_count,
        "already_in_campaign": already_in_campaign,
        "skipped": skipped,
        "duplicates": duplicates_out[:200],
        "problems": problems[:200],
        "problems_total": problems_total,
        "variables": variables_seen,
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
        "ct.company_id, co.name AS company_name, cp.name AS campaign_name "
        "FROM messages m "
        "JOIN contacts ct ON ct.id = m.contact_id "
        "LEFT JOIN companies co ON co.id = ct.company_id "
        "JOIN campaigns cp ON cp.id = m.campaign_id WHERE 1=1"
        # Stopped by taking the person out of the campaign, not rejected in Review.
        " AND NOT (m.status='skipped' AND EXISTS (SELECT 1 FROM campaign_removed g "
        "WHERE g.campaign_id=m.campaign_id AND g.contact_id=m.contact_id))"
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


# After this many failed attempts an email waits for the member to press Retry.
MAX_SEND_ATTEMPTS = 3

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
        "send_error=NULL, send_attempts=0, "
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
    s, a = _scope("cp.owner_email")
    with dbmod.atomic(conn):
        row = conn.execute(
            "SELECT m.status, m.approved_at, m.approved_recipient, m.revision, "
            "ct.email AS current_email "
            "FROM messages m JOIN contacts ct ON ct.id = m.contact_id "
            "JOIN campaigns cp ON cp.id = m.campaign_id "
            "WHERE m.id=?" + s, [message_id, *a]).fetchone()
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
            "  approved_at=?, approved_recipient=?, updated_at=?, "
            "  send_error=NULL, send_attempts=0 "
            "WHERE id=? AND revision=? AND status IN "
            + _NON_TERMINAL_STATUSES,
            (now, expected_recipient, now, message_id, expected_revision),
        )
        if cur.rowcount == 0:
            # Same-connection writes are serialized, so this is defensive.
            raise StaleReviewError(
                "message state changed during approval — refresh and retry")
    log_event(conn, "message_approved", entity=f"message:{message_id}")


def approve_batch(conn, campaign_id: int, items: list[tuple[int, int, str]]):
    """approve_message for a reviewed batch of (id, revision, recipient), in a
    fixed number of queries. Every message must belong to ``campaign_id`` in the
    acting workspace. Returns (approved ids, held {id, reason, detail})."""
    s, a = _scope("cp.owner_email")
    approved, held = [], []
    items = list({i[0]: i for i in items}.values())
    with dbmod.atomic(conn):
        rows = {r["id"]: r for r in conn.execute(
            "SELECT m.id, m.status, m.revision, ct.email FROM messages m "
            "JOIN contacts ct ON ct.id=m.contact_id "
            "JOIN campaigns cp ON cp.id=m.campaign_id WHERE m.campaign_id=?" + s,
            [campaign_id, *a]).fetchall()}
        ready = []
        for mid, revision, recipient in items:
            row = rows.get(mid)
            recipient = (recipient or "").strip().lower()
            current = ((row["email"] if row else "") or "").strip().lower()
            if row is None:
                held.append({"id": mid, "reason": "ineligible",
                             "detail": "message not found in this campaign"})
            elif not current:
                held.append({"id": mid, "reason": "ineligible",
                             "detail": "contact has no email address to approve for"})
            elif row["revision"] != revision or current != recipient:
                held.append({"id": mid, "reason": "changed",
                             "detail": "content or recipient changed since review"})
            elif row["status"] not in ("pending_approval", "approved", "scheduled"):
                held.append({"id": mid, "reason": "ineligible",
                             "detail": f"message in status '{row['status']}' cannot be approved"})
            else:
                ready.append((mid, revision, recipient))
        now = _now_iso()
        # Re-checks revision and status, so an edit that slips in is not covered.
        for part in dbmod._chunks(ready):
            marks = ",".join("(?,?,?)" for _ in part)
            done = {r[0] for r in conn.execute(
                "UPDATE messages SET status=CASE WHEN status='pending_approval' "
                "THEN 'approved' ELSE status END, approved_at=?, updated_at=?, "
                "send_error=NULL, send_attempts=0, "
                "approved_recipient=(SELECT LOWER(TRIM(ct.email)) FROM contacts ct "
                "WHERE ct.id=messages.contact_id) "
                "WHERE status IN " + _NON_TERMINAL_STATUSES +
                " AND (id, revision, (SELECT LOWER(TRIM(ct.email)) FROM contacts ct "
                f"WHERE ct.id=messages.contact_id)) IN (VALUES {marks}) RETURNING id",
                [now, now, *(v for item in part for v in item)]).fetchall()}
            for mid, _, _ in part:
                if mid in done:
                    approved.append(mid)
                else:
                    held.append({"id": mid, "reason": "changed",
                                 "detail": "message changed during approval"})
        actor = current_actor()
        dbmod.insert_many(conn, "events", "type,entity,summary,meta,actor",
                          [("message_approved", f"message:{mid}", "", "{}", actor)
                           for mid in approved])
    return approved, held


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
        "SELECT m.campaign_id, m.contact_id, m.status, ct.email, cp.owner_email "
        "FROM messages m JOIN campaigns cp ON cp.id=m.campaign_id "
        "JOIN contacts ct ON ct.id=m.contact_id WHERE m.id=?", (message_id,)).fetchone()
    if row is None:
        raise ValueError("message not found")
    if row["status"] != "skipped":
        raise ValueError("only a rejected draft can be restored")
    if row["contact_id"] in removed_ids(conn, row["campaign_id"]):
        raise ValueError("this person was removed from the campaign — add them back there first")
    email = (row["email"] or "").strip().lower()
    if email and scheduler.is_suppressed(email, *suppression_sets(conn, row["owner_email"])):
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


def sent_message_to(conn, recipient: str, owner: str | None = None) -> int | None:
    """The id of the most recent message actually dispatched to `recipient`
    (by approved_recipient — the exact address a send covered), or None. Used
    to tie an inbound reply/bounce to one of our outbound messages before
    acting on it; an inbound with no match is left for review. When `owner` is
    given, only that workspace's campaigns are considered."""
    norm = verify.normalize(recipient)
    if not norm:
        return None
    sql = ("SELECT m.id FROM messages m JOIN campaigns c ON c.id=m.campaign_id "
           "WHERE m.status IN ('sent','replied','bounced') "
           "AND LOWER(IFNULL(m.approved_recipient,''))=?")
    args: list[Any] = [norm]
    if owner is not None:
        sql += " AND LOWER(IFNULL(c.owner_email,''))=LOWER(?)"
        args.append(owner)
    sql += " ORDER BY datetime(m.sent_at) DESC LIMIT 1"
    row = conn.execute(sql, args).fetchone()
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


def _stop_followups_for_message(conn, msg: dict) -> dict:
    """Inner helper for stop_followups_for_message / reply storage: marks the
    matched message replied and stops that campaign's unsent follow-ups to the
    same contact. Caller owns the transaction (uses safe_commit)."""
    message_id = int(msg["id"])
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
        return _stop_followups_for_message(conn, msg)


def outbound_candidates(conn, recipient: str,
                        owner: str | None = None) -> dict:
    """Map campaign_id -> latest dispatched message id to `recipient`. Used to
    decide, when an inbound carries no Message-ID, whether an address match is
    unambiguous (exactly one campaign) or must go to review (two or more).
    When `owner` is given, only that workspace's campaigns are considered."""
    norm = verify.normalize(recipient)
    if not norm:
        return {}
    sql = ("SELECT m.campaign_id, m.id FROM messages m "
           "JOIN campaigns c ON c.id=m.campaign_id "
           "WHERE m.status IN ('sent','replied','bounced') "
           "AND LOWER(IFNULL(m.approved_recipient,''))=?")
    args: list[Any] = [norm]
    if owner is not None:
        sql += " AND LOWER(IFNULL(c.owner_email,''))=LOWER(?)"
        args.append(owner)
    sql += " ORDER BY datetime(m.sent_at) DESC"
    rows = conn.execute(sql, args).fetchall()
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


def seen_inbound(conn) -> set[str]:
    """Message-IDs of inbound mail already processed recently enough for the
    inbox reader (which looks back two weeks) to meet again."""
    return {r[0] for r in conn.execute(
        "SELECT uid FROM inbound_events "
        "WHERE datetime(created_at) >= datetime('now','-30 days')").fetchall()}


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
                        send_fn=None, max_send: int | None = None,
                        only_ids=None, hold_followups: bool = False) -> dict:
    """Run a dispatch pass honoring all safeguards.

    When ``send_fn`` is None (the default) nothing goes on the wire — this is
    the labeled simulation. When a ``send_fn(to_email, subject, body,
    from_email, from_name)`` is supplied (live sending), each message that
    passes every gate is claimed, transmitted, and released again if the send
    raises (counted under 'send_error'); see _transmit. All policy below is
    identical in both modes.

    Concurrency: evaluation (and, in simulation, marking) runs inside one
    atomic unit on this connection. The candidate snapshot includes approval evidence
    (approved_at), the bound recipient (approved_recipient), and the
    content revision; each marking is a conditional UPDATE re-checked
    against that snapshot, so an edit or schedule change that slips in
    cannot be marked sent (it is counted as held 'stale_state'). Live sends
    happen after that unit commits, so a slow mail server never holds a lock.

    ``only_ids`` limits the pass to the messages someone just reviewed, so
    sending one batch never releases other approved mail.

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
            "       m.revision, m.scheduled_at, m.step_number, m.subject, m.body, "
            "       m.send_attempts, ct.email AS email "
            "FROM messages m JOIN contacts ct ON ct.id=m.contact_id "
            "WHERE m.campaign_id=? AND m.status IN "
            "('approved','scheduled','pending_approval')",
            (campaign_id,),
        ).fetchall()
        msgs = [dict(r) for r in msgs if only_ids is None or r["id"] in only_ids]
        given_up = sum(m["send_attempts"] >= MAX_SEND_ATTEMPTS for m in msgs)
        msgs = [m for m in msgs if m["send_attempts"] < MAX_SEND_ATTEMPTS]
        sup_emails, sup_domains = suppression_sets(conn, campaign["owner_email"])

        by_id = {m["id"]: m for m in msgs}
        sent, held = 0, {"send_failed": given_up} if given_up else {}
        eval_msgs = msgs
        if hold_followups:
            blocked = {m["id"] for m in msgs
                       if int(m.get("step_number") or 1) > 1
                       and m["status"] in ("approved", "scheduled")}
            if blocked:
                held["replies_unchecked"] = held.get("replies_unchecked", 0) + len(blocked)
                eval_msgs = [m for m in msgs if m["id"] not in blocked]
        decisions = scheduler.evaluate(
            eval_msgs, now=now,
            quiet_start=campaign["quiet_start"], quiet_end=campaign["quiet_end"],
            daily_limit=campaign["daily_limit"], already_sent_today=already,
            suppressed_emails=sup_emails, suppressed_domains=sup_domains,
            tz=quiet_tz, max_send=max_send,
        )
        to_send: list[dict] = []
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
            if send_fn is not None:
                to_send.append(m)
                continue
            if _mark_simulated_sent(conn, d.message_id, m["status"],
                                    m["revision"], when_iso):
                log_event(conn, "message_sent", entity=f"message:{d.message_id}",
                          meta={"simulated": send_fn is None})
                sent += 1
            else:
                held["stale_state"] = held.get("stale_state", 0) + 1
    for m in to_send:
        outcome = _transmit(conn, campaign, m, send_fn, when_iso, today)
        if outcome == "sent":
            sent += 1
        else:
            held[outcome] = held.get(outcome, 0) + 1
    return {"sent": sent, "held": held, "simulated": send_fn is None}


def _transmit(conn, campaign: dict, m: dict, send_fn, when_iso: str,
              today: str) -> str:
    """Send one evaluated message for real; returns 'sent' or why it was held.

    The message is claimed (committed as 'sent') BEFORE it goes out, and put
    back if the send fails. Two passes can overlap (the scheduled worker and
    someone pressing Send), and a hosted pass can be cut off part way. Only one
    pass can win a claim, so nobody is emailed twice; if a pass dies in the
    instant between claim and send, one email is missed rather than repeated.

    The claim re-checks what may have changed since evaluation: the draft
    itself, the recipient's address, the campaign being paused, the daily
    limit, and new opt-outs."""
    from . import unsubscribe
    recipient = m["approved_recipient"]
    if scheduler.is_suppressed(recipient,
                               *suppression_sets(conn, campaign["owner_email"])):
        return "suppressed"
    claimed = conn.execute(
        "UPDATE messages SET status='sent', sent_at=?, updated_at=?, send_error=NULL "
        "WHERE id=? AND status=? AND revision=? AND approved_at IS NOT NULL "
        "AND EXISTS (SELECT 1 FROM contacts ct WHERE ct.id=messages.contact_id "
        "            AND LOWER(TRIM(ct.email))=?) "
        "AND EXISTS (SELECT 1 FROM campaigns c WHERE c.id=messages.campaign_id "
        "            AND c.status=?) "
        "AND NOT EXISTS (SELECT 1 FROM campaign_removed g WHERE g.campaign_id=messages.campaign_id "
        "                AND g.contact_id=messages.contact_id) "
        "AND (SELECT COUNT(*) FROM messages x WHERE x.campaign_id=? "
        "     AND x.status='sent' AND substr(IFNULL(x.sent_at,''),1,10)=?) < ?",
        (when_iso, _now_iso(), m["id"], m["status"], m["revision"], recipient,
         campaign["status"], campaign["id"], today, campaign["daily_limit"]))
    dbmod.safe_commit(conn)
    if claimed.rowcount != 1:
        return "stale_state"
    # Every live email carries a one-click opt-out link (compliance).
    text = (m.get("body") or "") + unsubscribe.footer_text(recipient)
    try:
        send_fn(recipient, m.get("subject") or "", text,
                campaign.get("from_email"), campaign.get("from_name"),
                message_id=m["id"])
    except Exception as e:  # mailer/provider errors; stay defensive
        why, final = mailer.explain(e)
        conn.execute(
            "UPDATE messages SET status=CASE WHEN EXISTS (SELECT 1 FROM campaign_removed g "
            "    WHERE g.campaign_id=messages.campaign_id AND g.contact_id=messages.contact_id) "
            "  THEN 'skipped' ELSE ? END, sent_at=NULL, updated_at=?, send_error=?, "
            "send_attempts=CASE WHEN ? THEN ? ELSE send_attempts+1 END "
            "WHERE id=? AND status='sent' AND revision=?",
            (m["status"], _now_iso(), why, final, MAX_SEND_ATTEMPTS, m["id"], m["revision"]))
        dbmod.safe_commit(conn)
        log_event(conn, "message_send_failed", entity=f"message:{m['id']}",
                  meta={"error": str(e)[:300], "reason": why}, actor=campaign.get("owner_email"))
        return "send_error"
    log_event(conn, "message_sent", entity=f"message:{m['id']}",
              meta={"simulated": False}, actor=campaign.get("owner_email"))
    return "sent"


def has_due_followups(conn, campaign_id: int,
                      now: datetime | None = None) -> bool:
    """True when this campaign has an approved/scheduled follow-up
    (step_number > 1) that is due now."""
    now = now or datetime.now(timezone.utc)
    rows = conn.execute(
        "SELECT status, approved_at, scheduled_at FROM messages "
        "WHERE campaign_id=? AND step_number > 1 "
        "AND status IN ('approved','scheduled')", (campaign_id,)).fetchall()
    for r in rows:
        if not (r["approved_at"] or "").strip():
            continue
        if r["status"] == "approved":
            return True
        if scheduler._due(r["scheduled_at"], now) is True:
            return True
    return False


def add_send_issues(conn, msgs: list[dict], owner: str | None) -> None:
    """Give each approved email that isn't going out an ``issue``: what state
    it is in and why, so nobody has to guess."""
    blocked = suppression_sets(conn, owner)
    for m in msgs:
        if m["status"] not in ("approved", "scheduled"):
            continue
        email = (m.get("email") or "").strip().lower()
        if not email:
            m["issue"] = {"state": "blocked", "text": "This contact has no email address."}
        elif scheduler.is_suppressed(email, *blocked):
            m["issue"] = {"state": "blocked", "text": "On your do-not-email list, so it won’t be sent."}
        elif email != m.get("approved_recipient"):
            m["issue"] = {"state": "blocked", "reapprove": True,
                          "text": "The address changed after you approved it. Approve it again to send."}
        elif m.get("send_error"):
            state = ("unconfirmed" if m["send_error"] == mailer.UNCONFIRMED else
                     "failed" if m["send_attempts"] >= MAX_SEND_ATTEMPTS else "retrying")
            m["issue"] = {"state": state, "text": m["send_error"]}


def add_waiting(conn, msgs: list[dict], campaign: dict, now: datetime | None = None) -> None:
    """Give each approved email that is fine but hasn't gone out yet a
    ``waiting``: the reason, and what it says to the member. Run after
    add_send_issues. Checks follow the order the send pass applies them."""
    from . import timezones
    now = now or datetime.now(timezone.utc)
    zone = campaign.get("timezone") or timezones.DEFAULT_ZONE
    local = timezones.to_zone(now, zone)

    def clock(when):
        days = (when.date() - local.date()).days
        day = {0: "today", 1: "tomorrow"}.get(days, f"on {when.strftime('%b')} {when.day}")
        return f"{when.hour % 12 or 12}:{when.minute:02d} {'AM' if when.hour < 12 else 'PM'} {day}"

    qs, qe = campaign["quiet_start"], campaign["quiet_end"]
    reply_unchecked = False
    if campaign["status"] == "active":
        camp_owner = campaign.get("owner_email") or ""
        if camp_owner:
            row = conn.execute(
                "SELECT 1 FROM sending_domains "
                "WHERE (LOWER(IFNULL(owner_email,''))=LOWER(?) OR owner_email IS NULL) "
                "AND " + reply_source_condition() + " "
                "AND reply_error IS NOT NULL "
                "UNION ALL "
                "SELECT 1 FROM mailboxes "
                "WHERE LOWER(IFNULL(owner_email,''))=LOWER(?) AND status='active' "
                "AND imap_verified_at IS NOT NULL AND check_error IS NOT NULL "
                "LIMIT 1", (camp_owner, camp_owner)).fetchone()
            reply_unchecked = row is not None
    if campaign["status"] != "active":
        every = ("inactive", "This campaign isn’t active. Activate it to send.")
    elif campaign.get("send_problem"):
        every = ("no_sender", "Waiting for a working sender.")
    elif scheduler.is_within_quiet_hours(local, qs, qe):
        opens = scheduler.next_send_time(local.replace(tzinfo=None), qs, qe)
        every = ("quiet_hours", f"Quiet hours. Sends after {clock(opens)} ({zone}).")
    elif conn.execute(
            "SELECT COUNT(*) FROM messages WHERE campaign_id=? AND status='sent' "
            "AND substr(IFNULL(sent_at,''),1,10)=?",
            (campaign["id"], local.date().isoformat())).fetchone()[0] >= campaign["daily_limit"]:
        every = ("daily_limit", f"Today’s limit of {campaign['daily_limit']} is reached. "
                                "Sending continues tomorrow.")
    else:
        every = ("next_run", "Goes out in an upcoming sending run.")
    for m in msgs:
        if m["status"] not in ("approved", "scheduled") or m.get("issue"):
            continue
        reason, text = every
        if m["status"] == "scheduled" and reason != "inactive":
            due = scheduler._due(m.get("scheduled_at"), now)
            if due is None:
                reason, text = "schedule_invalid", "Its send time isn’t valid. Schedule it again."
            elif not due:
                when = timezones.to_zone(datetime.fromisoformat(m["scheduled_at"].strip()), zone)
                reason, text = "scheduled", f"Scheduled for {clock(when)} ({zone})."
        if (reply_unchecked and int(m.get("step_number") or 1) > 1
                and reason not in ("inactive", "scheduled", "schedule_invalid")):
            reason = "replies_unchecked"
            text = ("Outreach couldn’t check for replies, so this follow-up is "
                    "waiting. It tries again every 15 minutes.")
        m["waiting"] = {"reason": reason, "text": text}


def confirm_sent(conn, message_id: int) -> None:
    """A person checked and the unconfirmed email did go out: record it as sent
    when it was attempted, so follow-ups and limits count it."""
    m = get_message(conn, message_id)
    if not m:
        raise KeyError(message_id)
    cur = conn.execute(
        "UPDATE messages SET status='sent', sent_at=updated_at, updated_at=?, send_error=NULL "
        "WHERE id=? AND send_error=? AND status IN ('approved','scheduled')",
        (_now_iso(), message_id, mailer.UNCONFIRMED))
    dbmod.safe_commit(conn)
    if cur.rowcount != 1:
        raise StaleReviewError("This email is no longer waiting to be confirmed.")
    log_event(conn, "message_sent", entity=f"message:{message_id}",
              meta={"simulated": False, "confirmed_by_member": True})


def retry_failed(conn, campaign_id: int, ids=None) -> int:
    """Let failed emails be tried again. Approval is untouched, so exactly what
    was approved goes out. Unconfirmed emails may already have been delivered,
    so only naming them in ``ids`` releases them. Returns how many were."""
    if not get_campaign(conn, campaign_id):
        raise KeyError(campaign_id)
    rows = conn.execute(
        "SELECT id, send_error FROM messages WHERE campaign_id=? AND send_error IS NOT NULL "
        "AND status IN ('approved','scheduled')", (campaign_id,)).fetchall()
    rows = [r[0] for r in rows
            if (r[1] != mailer.UNCONFIRMED if ids is None else r[0] in ids)]
    for part in dbmod._chunks(rows):
        conn.execute("UPDATE messages SET send_attempts=0, send_error=NULL, updated_at=? "
                     "WHERE status IN ('approved','scheduled') AND id IN ("
                     + ",".join("?" * len(part)) + ")", [_now_iso(), *part])
    dbmod.safe_commit(conn)
    return len(rows)


def set_send_problem(conn, campaign: dict, text: str | None) -> None:
    """Remember why the worker could not send for a campaign (None: it could)."""
    if campaign.get("send_problem") != text:
        conn.execute("UPDATE campaigns SET send_problem=? WHERE id=?", (text, campaign["id"]))
        dbmod.safe_commit(conn)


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

def _suppression_scope() -> tuple[str, list]:
    """Which do-not-email rows the acting member may see and remove: their own,
    plus shared ones (opt-outs, bounces, rows from before ownership existed)
    that concern one of their contacts or that they added themselves."""
    actor = current_actor()
    if actor is None:
        return "", []
    return (" AND (suppressions.owner_email=? OR (suppressions.owner_email IS NULL AND ("
            "EXISTS (SELECT 1 FROM contacts c WHERE (c.owner_email=? OR c.owner_email IS NULL) "
            "AND (LOWER(c.email)=LOWER(suppressions.email) "
            "OR LOWER(c.email) LIKE ? || LOWER(suppressions.domain))) "
            "OR EXISTS (SELECT 1 FROM events e WHERE e.actor=? "
            "AND e.type IN ('suppression_added','opt_out') "
            "AND e.summary IN (suppressions.email, suppressions.domain)))))",
            [actor, actor, "%@", actor])


def list_suppressions(conn) -> list[dict]:
    s, a = _suppression_scope()
    return dbmod.rows_to_list(conn.execute(
        "SELECT * FROM suppressions WHERE 1=1" + s +
        " ORDER BY datetime(created_at) DESC", a).fetchall())


def add_suppression(conn, email: str = "", domain: str = "",
                    reason: str = "manual", note: str = "") -> int:
    email = verify.normalize(email) or None
    domain = (domain or "").strip().lower() or None
    if not email and not domain:
        raise ValueError("email or domain required")
    # A row the member adds is theirs. Opt-outs and bounces recorded without a
    # member (public link, worker) have no owner and apply to every workspace.
    cur = conn.execute(
        "INSERT OR IGNORE INTO suppressions (email,domain,reason,note,owner_email) "
        "VALUES (?,?,?,?,?)", (email, domain, reason, note, current_actor()),
    )
    dbmod.safe_commit(conn)
    if cur.rowcount > 0:
        log_event(conn, "opt_out" if reason == "opt_out" else "suppression_added",
                  email or domain or "", meta={"reason": reason})
    return int(cur.lastrowid or 0) if cur.rowcount > 0 else 0


def remove_suppression(conn, suppression_id: int) -> bool:
    s, a = _suppression_scope()
    cur = conn.execute("DELETE FROM suppressions WHERE id=?" + s, [suppression_id, *a])
    dbmod.safe_commit(conn)
    return cur.rowcount > 0


def suppression_sets(conn, owner: str | None = None) -> tuple[set[str], set[str]]:
    """Addresses and domains that must not be emailed by ``owner``: their own
    list plus every shared row. Without an owner, everything counts."""
    emails, domains = set(), set()
    where = " WHERE owner_email=? OR owner_email IS NULL" if owner else ""
    for row in conn.execute("SELECT email, domain FROM suppressions" + where,
                            [owner] if owner else []):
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
    s, args = _scope("mt.owner_email")
    sql += s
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
    elif contact_id and get_contact(conn, contact_id) is None:
        raise ValueError("contact not found")
    elif company_id and get_company(conn, company_id) is None:
        raise ValueError("company not found")
    cur = conn.execute(
        "INSERT INTO meetings (contact_id,company_id,title,scheduled_at,status,notes,"
        "owner_email) VALUES (?,?,?,?,?,?,?)",
        (contact_id, company_id, data.get("title"),
         data["scheduled_at"], data.get("status", "scheduled"), data.get("notes"),
         current_actor()),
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
        "AND status='scheduled'" + s, a)
    ss, sa = _suppression_scope()
    suppressed = scalar("SELECT COUNT(*) FROM suppressions WHERE 1=1" + ss, sa)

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
