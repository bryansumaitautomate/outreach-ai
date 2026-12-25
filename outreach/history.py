"""When a contact, company or campaign was added, and what happened since.

Built from what is already stored: row dates, plus the event log. Records made
before edits were logged still show when they were added, drafted and sent.
A fixed number of queries, however many emails there are."""

from __future__ import annotations

from datetime import datetime, timezone

from . import db as dbmod
from . import mailer, models

MAX_MESSAGES = 300      # newest emails looked at
MAX_ENTRIES = 100       # lines returned

_MESSAGE_EVENTS = {
    "message_edited": "Draft edited", "message_approved": "Email approved",
    "message_skipped": "Draft rejected", "message_restored": "Draft restored",
    "message_scheduled": "Email scheduled", "message_replied": "Replied",
    "message_bounced": "Email bounced", "message_sent": "Email sent",
    "message_send_failed": "Sending failed",
}
_STATUS = {"active": "Activated", "paused": "Paused", "completed": "Completed",
           "draft": "Moved back to draft"}
_SUPPRESSED = {"opt_out": "Unsubscribed", "bounce": "Blocked: address bounced",
               "complaint": "Blocked: marked as spam"}


def utc(value) -> str | None:
    """Stored times are UTC, with or without saying so. Always say so."""
    try:
        t = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    t = t.replace(tzinfo=timezone.utc) if t.tzinfo is None else t.astimezone(timezone.utc)
    return t.replace(microsecond=0).isoformat()


def _name(row) -> str:
    return (f"{row['first_name'] or ''} {row['last_name'] or ''}".strip()
            or row["email"] or "(no name)")


def _events(conn, entities: list[str]) -> list[dict]:
    if not entities:
        return []
    marks = ",".join("?" * len(entities))
    rows = dbmod.rows_to_list(conn.execute(
        f"SELECT type, entity, meta, created_at FROM events WHERE entity IN ({marks}) "
        "ORDER BY id DESC LIMIT 1000", entities).fetchall())
    for r in rows:
        r["meta"] = dbmod.load_json(r["meta"], {})
    return rows


def _messages(conn, kind: str, record_id: int) -> list[dict]:
    column = {"contact": "m.contact_id", "company": "ct.company_id",
              "campaign": "m.campaign_id"}[kind]
    s, a = models._scope("cp.owner_email")
    s2, a2 = models._scope("ct.owner_email")
    return dbmod.rows_to_list(conn.execute(
        "SELECT m.id, m.subject, m.status, m.approved_at, m.sent_at, m.created_at, "
        "m.updated_at, ct.first_name, ct.last_name, ct.email, cp.name AS campaign_name "
        "FROM messages m JOIN contacts ct ON ct.id=m.contact_id "
        f"JOIN campaigns cp ON cp.id=m.campaign_id WHERE {column}=?" + s + s2 +
        " ORDER BY m.updated_at DESC, m.id DESC LIMIT ?",
        [record_id, *a, *a2, MAX_MESSAGES]).fetchall())


def _message_entries(conn, kind: str, msgs: list[dict]) -> list[tuple]:
    """(time, text, detail, person) for each step an email went through."""
    out, logged = [], {}
    by_id = {m["id"]: m for m in msgs}

    def add(m, when, text, reason=""):
        subject = f"“{m['subject']}”" if m["subject"] else "(no subject)"
        where = {"contact": f"{subject} · {m['campaign_name']}",
                 "company": m["campaign_name"], "campaign": ""}[kind]
        out.append((when, text, " · ".join(x for x in (where, reason) if x),
                    "" if kind == "contact" else _name(m)))

    for e in _events(conn, [f"message:{i}" for i in by_id]):
        text = _MESSAGE_EVENTS.get(e["type"])
        if not text:
            continue
        m, reason = by_id[int(e["entity"].split(":")[1])], ""
        if e["type"] == "message_sent" and e["meta"].get("simulated"):
            text = "Email sent (simulated, nothing left the app)"
        elif e["type"] == "message_send_failed":
            reason = e["meta"].get("reason") or ""
            if reason == mailer.UNCONFIRMED:
                text = "Sending not confirmed"
        logged.setdefault(m["id"], set()).add(e["type"])
        add(m, e["created_at"], text, reason)
    for m in msgs:
        seen = logged.get(m["id"], set())
        add(m, m["created_at"], "Draft written")
        # Steps recorded only on the email itself: replies and bounces the app
        # picked up on its own, and anything from before events were kept.
        if m["approved_at"] and "message_approved" not in seen:
            add(m, m["approved_at"], "Email approved")
        if m["sent_at"] and "message_sent" not in seen:
            add(m, m["sent_at"], "Email sent")
        for status, event, text in (("replied", "message_replied", "Replied"),
                                    ("bounced", "message_bounced", "Email bounced"),
                                    ("skipped", "message_skipped", "Email stopped, not sent")):
            if m["status"] == status and event not in seen:
                add(m, m["updated_at"], text)
    return out


def _people(names: list[str]) -> str:
    names = list(dict.fromkeys(names))
    return ", ".join(names) if len(names) <= 3 else f"{', '.join(names[:3])} and {len(names) - 3} more"


def build(conn, kind: str, record_id: int) -> dict | None:
    record = {"contact": models.get_contact, "company": models.get_company,
              "campaign": models.get_campaign}[kind](conn, record_id)
    if not record:
        return None
    entries, added = [], "Created" if kind == "campaign" else "Added"
    if kind == "company" and "OpenStreetMap" in (record.get("signals") or []):
        added = "Added from Find prospects"
    for e in _events(conn, [f"{kind}:{record_id}"]):
        if e["type"] == "contact_enriched":
            added = "Added from Find contacts"
        elif e["type"] == f"{kind}_updated":
            entries.append((e["created_at"], "Edited", ", ".join(e["meta"].get("fields", [])), ""))
        elif e["type"] == "campaign_status":
            entries.append((e["created_at"], _STATUS.get(e["meta"].get("to"), "Status changed"), "", ""))
        elif e["type"] == "followups_approved":
            entries.append((e["created_at"], "Follow-ups approved", "", ""))
        elif e["type"] == "followups_withdrawn":
            entries.append((e["created_at"], "Follow-up approvals withdrawn", "", ""))
        elif e["type"] in ("campaign_person_removed", "campaign_person_added_back"):
            text = ("Removed from campaign" if e["type"].endswith("removed")
                    else "Added back to campaign")
            name = e["meta"].get("name") or ""
            entries.append((e["created_at"], text, *(("", name) if kind == "campaign" else (name, ""))))
        elif e["type"] == "campaign_people_added" and kind == "campaign":
            meta = e["meta"]
            names = [str(n) for n in (meta.get("names") or []) if n]
            total = int(meta.get("count") or len(names))
            extra = max(0, total - len(names))
            detail = _people(names) if names else ""
            if extra:
                detail = (detail + " " if detail else "") + f"and {extra} more people"
            elif not detail and total:
                detail = f"{total} people"
            entries.append((e["created_at"], "Added to campaign", detail, ""))
        elif e["type"] == "message_deleted":
            entries.append((e["created_at"], "Draft deleted", "", ""))
    msgs = _messages(conn, kind, record_id)
    entries += _message_entries(conn, kind, msgs)
    if kind == "contact":
        s, a = models._scope("c.owner_email")
        for r in conn.execute(
                "SELECT c.name, cp.added_at FROM campaign_people cp "
                "JOIN campaigns c ON c.id=cp.campaign_id WHERE cp.contact_id=?"
                + s, [record_id, *a]).fetchall():
            entries.append((r["added_at"], "Added to campaign", r["name"] or "", ""))
    if kind == "company":
        s, a = models._scope()
        entries += [(r["created_at"], "Contact added", "", _name(r)) for r in conn.execute(
            "SELECT first_name, last_name, email, created_at FROM contacts WHERE company_id=?"
            + s + " ORDER BY id DESC LIMIT ?", [record_id, *a, MAX_MESSAGES]).fetchall()]
    if kind == "contact" and record.get("email"):
        s, a = models._suppression_scope()
        entries += [(r["created_at"], _SUPPRESSED.get(r["reason"], "Added to the suppression list"), "", "")
                    for r in conn.execute(
                        "SELECT reason, created_at FROM suppressions WHERE LOWER(email)=LOWER(?)"
                        + s, [record["email"], *a]).fetchall()]

    # The same step for many people in the same minute is one line.
    lines: dict[tuple, dict] = {}
    for when, text, detail, person in entries:
        at = utc(when)
        if not at:
            continue
        line = lines.setdefault((at[:16], text, detail) if person else (at, text, detail, len(lines)),
                                {"at": at, "text": text, "detail": detail, "people": []})
        line["at"] = max(line["at"], at)
        if person:
            line["people"].append(person)
    out = sorted(lines.values(), key=lambda x: x["at"], reverse=True)
    for x in out:
        x["detail"] = " · ".join(p for p in (_people(x.pop("people")), x["detail"]) if p)
    more = len(out) > MAX_ENTRIES or len(msgs) >= MAX_MESSAGES
    created = utc(record.get("created_at"))
    return {"created_at": created, "more": more,
            "entries": out[:MAX_ENTRIES] + ([{"at": created, "text": added, "detail": ""}]
                                            if created else [])}
