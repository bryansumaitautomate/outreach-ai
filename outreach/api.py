"""JSON API handlers.

Handlers receive (conn, params, body) and return (status, payload). The HTTP
layer (server.py) performs routing, origin checks, size limits and static
serving; this module owns validation and business logic.

Validation policy: reject (HTTP 400) rather than silently truncate. Length
caps keep the local DB sane; they are not a security boundary (the server is
loopback-only) but a correctness/UX guard.
"""
from __future__ import annotations

import json
import re
import threading
from datetime import datetime, timedelta, timezone

from . import config, csv_io, db as dbmod, history, models, scheduler, timezones


class ApiError(Exception):
    def __init__(self, status: int, message: str, code: str | None = None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code        # lets the UI react without parsing the text


# The signed-in user (not the workspace owner) is needed for defaults such as
# the reply-copy forwarding address. server.py sets it per request.
_login_tls = threading.local()


def set_login_email(email: str | None) -> None:
    _login_tls.email = (email or None)


def _login_email() -> str | None:
    return getattr(_login_tls, "email", None)


# ---- validation helpers ---------------------------------------------------

LIMITS = {
    "nova_text": 4000,
    "name": 200, "first_name": 100, "last_name": 100, "title": 200,
    "email": 254, "phone": 60, "linkedin": 300, "location": 200,
    "domain": 253, "industry": 100, "size": 50, "website": 300,
    "notes": 5000, "subject": 500, "body": 20000, "reason": 60, "note": 500,
    "campaign_name": 200, "from_name": 120, "from_email": 254,
    "description": 2000,
}


def req_str(body: dict, key: str, *, max_key: str | None = None) -> str:
    value = body.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ApiError(400, f"'{key}' is required")
    cap = LIMITS.get(max_key or key, 500)
    if len(value) > cap:
        raise ApiError(400, f"'{key}' exceeds {cap} characters")
    return value.strip()


def opt_str(body: dict, key: str) -> str | None:
    if key not in body or body[key] is None:
        return None
    if not isinstance(body[key], str):
        raise ApiError(400, f"'{key}' must be a string")
    cap = LIMITS.get(key, 500)
    if len(body[key]) > cap:
        raise ApiError(400, f"'{key}' exceeds {cap} characters")
    return body[key].strip()


def opt_int(body: dict, key: str, lo: int = 0, hi: int = 100000) -> int | None:
    if key not in body or body[key] is None:
        return None
    try:
        v = int(body[key])
    except (TypeError, ValueError):
        raise ApiError(400, f"'{key}' must be an integer")
    if v < lo or v > hi:
        raise ApiError(400, f"'{key}' must be between {lo} and {hi}")
    return v


def opt_pin(body: dict) -> dict:
    """A map pin: both numbers, in range, or neither."""
    lat, lon = body.get("lat"), body.get("lon")
    if lat is None and lon is None:
        return {"lat": None, "lon": None}
    if (type(lat) not in (int, float) or type(lon) not in (int, float)
            or not (-90 <= lat <= 90 and -180 <= lon <= 180)):
        raise ApiError(400, "that isn't a valid position on the map")
    return {"lat": float(lat), "lon": float(lon)}


# ---- handlers ---------------------------------------------------------------

def meta(conn, params, body):
    from . import __version__, personalize, verify, mailer, dns_checks, secrets
    live = mailer.is_live()
    mx = dns_checks.available()
    return 200, {
        "app": "Outreach (local-first workspace)",
        "version": __version__,
        "send_live": live,
        "ai_available": secrets.available(),
        "mx_verification": mx,
        "disclaimers": {
            "sending": (
                "LIVE sending is ENABLED — approved messages are actually sent "
                "over SMTP. Every send still passes approval, recipient binding, "
                "suppression, daily limits and quiet hours."
                if live else
                "No email is sent. Dispatch is a clearly labeled local "
                "simulation so the workflow can be exercised safely."),
            "verification": (
                "Email checks validate syntax AND the domain's mail servers "
                "(MX) via DNS. A valid mailbox is still not guaranteed."
                if mx else
                "Email checks are syntax-only heuristics. Deliverability "
                "(MX) is not verified unless dnspython is installed."),
            "data": "All sample data is synthetic. Metrics reflect local data only.",
        },
        "template_tokens": personalize.KNOWN_TOKENS,
        "email_statuses": ["unverified", "valid", "risky", "invalid"],
        "verify_note": verify.classify.__doc__ or "",
    }


def dashboard(conn, params, body):
    m = models.dashboard_metrics(conn)
    return 200, {
        "metrics": m,
        "events": models.recent_events(conn, limit=12),
        "upcoming_meetings": models.list_meetings(conn, upcoming_only=True, limit=6),
        "review_queue_count": len(models.list_messages(conn, status="pending_approval",
                                                       limit=10000)),
        "unread_replies": _unread_replies(conn),
    }


def companies_list(conn, params, body):
    return 200, {
        "companies": models.list_companies(
            conn,
            q=params.get("q", ""), industry=params.get("industry", ""),
            signal=params.get("signal", "")),
        "industries": models.industries(conn),
        "signals": models.all_signals(conn),
    }


def company_get(conn, params, body, company_id: int):
    c = models.get_company(conn, company_id)
    if not c:
        raise ApiError(404, "company not found")
    c["contacts"] = models.list_contacts(conn, company_id=company_id)
    return 200, c


def company_create(conn, params, body):
    name = req_str(body, "name", max_key="campaign_name")
    cid = models.upsert_company(conn, {
        "name": name,
        "domain": opt_str(body, "domain"),
        "industry": opt_str(body, "industry"),
        "size": opt_str(body, "size"),
        "location": opt_str(body, "location"),
        "website": opt_str(body, "website"),
        "signals": body.get("signals") or [],
        "notes": opt_str(body, "notes"),
        **opt_pin(body),
    })
    models.log_event(conn, "company_added", name, entity=f"company:{cid}")
    return 200, {"id": cid}


def _history(conn, kind: str, record_id: int):
    out = history.build(conn, kind, record_id)
    if out is None:
        raise ApiError(404, f"{kind} not found")
    return 200, out


def company_history(conn, params, body, company_id: int):
    return _history(conn, "company", company_id)


def contact_history(conn, params, body, contact_id: int):
    return _history(conn, "contact", contact_id)


def campaign_history(conn, params, body, campaign_id: int):
    return _history(conn, "campaign", campaign_id)


def company_update(conn, params, body, company_id: int):
    existing = models.get_company(conn, company_id)
    if not existing:
        raise ApiError(404, "company not found")
    # Merge the patch over the CURRENT row first: a partial update must
    # change only what was sent (upserting by name+domain alone could
    # duplicate the row or null out unmentioned fields).
    merged = {k: existing.get(k) for k in
              ("name", "domain", "industry", "size", "location", "website",
               "signals", "notes", "lat", "lon")}
    if "lat" in body or "lon" in body:
        merged.update(opt_pin(body))
    elif "location" in body and opt_str(body, "location") != existing.get("location"):
        merged.update(lat=None, lon=None)       # the old pin is for the old address
    for k in ("domain", "industry", "size", "location", "website", "notes"):
        if k in body:
            merged[k] = opt_str(body, k)
    if "name" in body:
        merged["name"] = req_str(body, "name", max_key="campaign_name")
    if "signals" in body:
        merged["signals"] = body.get("signals") or []
    import sqlite3
    try:
        models.upsert_company(conn, {"id": company_id, **merged})
    except sqlite3.IntegrityError:
        raise ApiError(409, "You already have a company with that name and website.")
    return 200, {"ok": True}


def company_delete(conn, params, body, company_id: int):
    models.delete_company(conn, company_id)
    return 200, {"ok": True}


def contacts_list(conn, params, body):
    cid = params.get("company_id")
    lid = params.get("list_id")
    limit = 5000
    if params.get("limit") not in (None, ""):
        raw = str(params.get("limit")).strip()
        try:
            limit = int(raw)
        except ValueError:
            raise ApiError(400, "'limit' must be a whole number from 1 to 20000")
        if limit < 1 or limit > 20000:
            raise ApiError(400, "'limit' must be a whole number from 1 to 20000")
    contacts = models.list_contacts(
        conn, q=params.get("q", ""),
        company_id=int(cid) if cid else None,
        email_status=params.get("email_status", ""),
        list_id=int(lid) if lid else None,
        limit=limit)
    brief = str(params.get("brief") or "").lower() in ("1", "true", "yes")
    if brief:
        keys = ("id", "first_name", "last_name", "email", "email_status",
                "company_name")
        out = [{k: c.get(k) for k in keys} for c in contacts]
    else:
        out = [{k: v for k, v in c.items() if k != "custom"} for c in contacts]
    return 200, {"contacts": out}


# -- Contact lists / folders -------------------------------------------------

def lists_list(conn, params, body):
    return 200, {"lists": models.list_contact_lists(conn)}


def list_create(conn, params, body):
    try:
        lid = models.create_contact_list(conn, req_str(body, "name"))
    except ValueError as e:
        raise ApiError(400, str(e))
    # Optionally seed with contacts in the same call.
    ids = body.get("contact_ids")
    added = 0
    if isinstance(ids, list) and ids:
        added = models.add_contacts_to_list(conn, lid, [int(i) for i in ids
                                                        if isinstance(i, int)])
    return 200, {"id": lid, "added": added}


def list_update(conn, params, body, list_id: int):
    try:
        models.rename_contact_list(conn, list_id, req_str(body, "name"))
    except KeyError:
        raise ApiError(404, "list not found")
    except ValueError as e:
        raise ApiError(400, str(e))
    return 200, {"ok": True}


def list_delete(conn, params, body, list_id: int):
    try:
        models.delete_contact_list(conn, list_id)
    except KeyError:
        raise ApiError(404, "list not found")
    return 200, {"ok": True}


def list_add_contacts(conn, params, body, list_id: int):
    ids = body.get("contact_ids")
    if not isinstance(ids, list) or not ids:
        raise ApiError(400, "'contact_ids' must be a non-empty list")
    if len(ids) > 5000:
        raise ApiError(400, "too many contacts in one call (max 5000)")
    try:
        added = models.add_contacts_to_list(
            conn, list_id, [int(i) for i in ids if isinstance(i, int)])
    except KeyError:
        raise ApiError(404, "list not found")
    return 200, {"added": added}


def list_remove_contact(conn, params, body, list_id: int, contact_id: int):
    try:
        models.remove_contact_from_list(conn, list_id, contact_id)
    except KeyError:
        raise ApiError(404, "list not found")
    return 200, {"ok": True}


def contact_get(conn, params, body, contact_id: int):
    c = models.get_contact(conn, contact_id)
    if not c:
        raise ApiError(404, "contact not found")
    return 200, c


def _validated_custom(body: dict):
    """Validate the optional 'custom' patch (dict of name -> text)."""
    from . import personalize
    if "custom" not in body:
        return None
    raw = body.get("custom")
    if not isinstance(raw, dict):
        raise ApiError(400, "'custom' must be an object mapping names to text")
    patch = {}
    for name, value in raw.items():
        why = personalize.custom_name_error(name)
        if why:
            raise ApiError(400, why)
        if not isinstance(value, str):
            raise ApiError(400, f"custom variable “{name}” must be text")
        if len(value) > personalize.MAX_CUSTOM_VALUE:
            raise ApiError(400, f"custom variable “{name}” is longer than "
                                f"{personalize.MAX_CUSTOM_VALUE} characters")
        patch[name] = value
    return patch


def contact_create(conn, params, body):
    from . import verify
    email = opt_str(body, "email")
    raw_first = body.get("first_name", "")
    if raw_first is None:
        raw_first = ""
    if not isinstance(raw_first, str):
        raise ApiError(400, "'first_name' must be a string")
    first = raw_first.strip()
    if len(first) > LIMITS["first_name"]:
        raise ApiError(400, f"'first_name' exceeds {LIMITS['first_name']} characters")
    if email:
        if verify.classify(email).status == "invalid":
            raise ApiError(400, "email address is not syntactically valid")
    if not first and not email:
        raise ApiError(400, "'first_name' is required when there is no email address")
    company_id = opt_int(body, "company_id")
    if company_id and not models.get_company(conn, company_id):
        raise ApiError(404, "company not found")
    custom = _validated_custom(body)
    data = {
        "company_id": company_id,
        "first_name": first,
        "last_name": opt_str(body, "last_name"),
        "title": opt_str(body, "title"),
        "email": email,
        "phone": opt_str(body, "phone"),
        "linkedin": opt_str(body, "linkedin"),
        "location": opt_str(body, "location"),
    }
    if custom is not None:
        data["custom"] = custom
    try:
        cid = models.upsert_contact(conn, data)
    except ValueError as e:
        raise ApiError(400, str(e))
    return 200, {"id": cid}


def contact_update(conn, params, body, contact_id: int):
    from . import verify
    existing = models.get_contact(conn, contact_id)
    if not existing:
        raise ApiError(404, "contact not found")
    data = {k: opt_str(body, k) for k in
            ["last_name", "title", "phone", "linkedin", "location"] if k in body}
    if "email" in body:
        email = opt_str(body, "email")
        if email and verify.classify(email).status == "invalid":
            raise ApiError(400, "email address is not syntactically valid")
        data["email"] = email
    final_email = data["email"] if "email" in data else existing.get("email")
    if "first_name" in body:
        raw_first = body.get("first_name")
        if raw_first is None:
            raw_first = ""
        if not isinstance(raw_first, str):
            raise ApiError(400, "'first_name' must be a string")
        first = raw_first.strip()
        if len(first) > LIMITS["first_name"]:
            raise ApiError(400, f"'first_name' exceeds {LIMITS['first_name']} characters")
        data["first_name"] = first
    final_first = data["first_name"] if "first_name" in data \
        else (existing.get("first_name") or "")
    if not (final_first or "").strip() and not (final_email or "").strip():
        raise ApiError(400, "'first_name' is required when there is no email address")
    if "company_id" in body:
        data["company_id"] = opt_int(body, "company_id")
    custom = _validated_custom(body)
    if custom is not None:
        data["custom"] = custom
    merged = {**existing, **data}
    if custom is None:
        merged.pop("custom", None)
    try:
        models.upsert_contact(conn, merged)
    except ValueError as e:
        raise ApiError(400, str(e))
    return 200, {"ok": True}


def contact_delete(conn, params, body, contact_id: int):
    models.delete_contact(conn, contact_id)
    return 200, {"ok": True}


def contact_reverify(conn, params, body, contact_id: int):
    from . import dns_checks
    try:
        result = models.reverify_contact(conn, contact_id)
    except KeyError:
        raise ApiError(404, "contact not found")
    contact = models.get_contact(conn, contact_id)
    email = (contact or {}).get("email")
    if email and dns_checks.available():
        mx = dns_checks.check_email(email)
        result["deliverability"] = mx["status"]
        result["mx"] = mx
        if mx["status"] == "undeliverable":
            # A confirmed dead domain (no MX/A, or NXDOMAIN) is a real invalid.
            conn.execute("UPDATE contacts SET email_status='invalid' WHERE id=?",
                         (contact_id,))
            dbmod.safe_commit(conn)
            result["status"] = "invalid"
        result["note"] = {
            "deliverable": "Syntax OK and the domain accepts mail (MX found).",
            "undeliverable": "The domain has no reachable mail server (MX/A) — "
                             "messages would bounce. Marked invalid.",
            "unknown": "Syntax checked; the domain's mail servers could not be "
                       "confirmed right now.",
        }[mx["status"]]
    else:
        result["note"] = ("Syntax-only check. Install dnspython to also verify "
                          "the domain's mail servers (MX).")
    return 200, result


def company_enrich(conn, params, body, company_id: int):
    """Read the company's own website and SUGGEST contacts for review. Saves
    nothing, sends nothing. Returns suggestions + notes + pages read."""
    from . import enrich, peoplefinder
    try:
        result = enrich.enrich_company(conn, company_id)
    except KeyError:
        raise ApiError(404, "company not found")
    except enrich.EnrichError as e:
        raise ApiError(400, str(e))
    # Augment with the member's bring-your-own-key data provider (e.g.
    # Hunter.io), if they've configured one. Provider suggestions are merged
    # into the same review-before-save list, de-duplicated against the ones
    # already found on the website. A provider failure is reported, not fatal.
    try:
        extra = peoplefinder.find_for_company(conn, company_id)
    except peoplefinder.ProviderError as e:
        result.setdefault("notes", []).append(f"enrichment provider: {e}")
        extra = {"configured": False, "suggestions": []}
    if extra.get("configured"):
        have = {(s.get("email") or "").strip().lower()
                for s in result["suggestions"] if s.get("email")}
        added = 0
        for s in extra["suggestions"]:
            em = (s.get("email") or "").strip().lower()
            if em and em in have:
                continue
            if em:
                have.add(em)
            result["suggestions"].append(s)
            added += 1
        result["provider"] = extra.get("provider_label") or extra.get("provider")
        result["provider_added"] = added
    return 200, result


def company_enrich_save(conn, params, body, company_id: int):
    """Save the specific people the user confirmed. Insert-only: never
    overwrites an existing contact; duplicates are reported, not changed."""
    if not models.get_company(conn, company_id):
        raise ApiError(404, "company not found")
    people = body.get("people")
    if not isinstance(people, list) or not people:
        raise ApiError(400, "no people selected to save")
    if len(people) > 20:
        raise ApiError(400, "too many people in one save")
    created, skipped = [], []
    for p in people:
        if not isinstance(p, dict):
            continue
        data = {
            "company_id": company_id,
            "first_name": (p.get("first_name") or "").strip()[:120],
            "last_name": (p.get("last_name") or "").strip()[:120],
            "title": (p.get("title") or "").strip()[:200] or None,
            "email": (p.get("email") or "").strip()[:254] or None,
        }
        if not (data["first_name"] or data["email"]):
            continue  # nothing identifying to save
        cid, made = models.add_contact_if_absent(conn, data)
        (created if made else skipped).append({"id": cid, **data})
    return 200, {"created": created, "skipped": skipped,
                 "note": "Saved as unverified (found, not verified). "
                         "Existing contacts were left unchanged."}


def campaigns_list(conn, params, body):
    camps = models.list_campaigns(conn)
    owed = models.next_followups(conn, [c for c in camps if (c.get("step_count") or 0) > 1])
    for c in camps:
        people = owed.get(c["id"], {}).values()
        c["followups"] = {"count": len(people),
                          "next_at": min((p["due_at"] for p in people if p["due_at"]), default=None)}
    return 200, {"campaigns": camps}


def campaign_get(conn, params, body, campaign_id: int):
    c = models.get_campaign(conn, campaign_id)
    if not c:
        raise ApiError(404, "campaign not found")
    c["own_people"] = bool(c.get("own_people"))
    c["sender_warning"] = models.sender_domain_warning(conn, c.get("from_email"))
    c["followups"] = models.next_followups(conn, [c]).get(campaign_id, {})
    c["removed"] = models.removed_people(conn, campaign_id)
    return 200, c


def _campaign_owned(conn, campaign_id: int):
    campaign = models.get_campaign(conn, campaign_id)
    if not campaign:
        raise ApiError(404, "campaign not found")
    return campaign


def _opt_bool(body: dict, key: str, default: bool) -> bool:
    if key not in body:
        return default
    if type(body[key]) is not bool:
        raise ApiError(400, f"'{key}' must be true or false")
    return body[key]


def campaign_people_list(conn, params, body, campaign_id: int):
    campaign = _campaign_owned(conn, campaign_id)
    return 200, models.campaign_people_overview(conn, campaign)


def campaign_people_add(conn, params, body, campaign_id: int):
    _campaign_owned(conn, campaign_id)
    import sqlite3
    has_ids = "contact_ids" in body and body.get("contact_ids") is not None
    has_text = "text" in body and body.get("text") is not None
    if has_ids and has_text:
        raise ApiError(400, "Provide either 'contact_ids' or 'text', not both.")
    if not has_ids and not has_text:
        raise ApiError(400, "'contact_ids' or 'text' is required")
    skip_other = _opt_bool(body, "skip_other_campaigns", True)
    dry_run = _opt_bool(body, "dry_run", False)
    try:
        if has_ids:
            ids = body.get("contact_ids")
            if not isinstance(ids, list) or not (1 <= len(ids) <= 5000) \
                    or any(type(i) is not int for i in ids):
                raise ApiError(400, "'contact_ids' must be a list of 1 to 5000 integers")
            result = models.add_people_to_campaign(
                conn, campaign_id, contact_ids=ids,
                skip_other_campaigns=skip_other, dry_run=dry_run)
        else:
            text = body.get("text")
            if not isinstance(text, str):
                raise ApiError(400, "'text' must be a string")
            rows = csv_io.parse_people_text(text)
            result = models.add_people_to_campaign(
                conn, campaign_id, rows=rows,
                skip_other_campaigns=skip_other, dry_run=dry_run,
                source="line")
    except sqlite3.IntegrityError:
        raise ApiError(409, "Those people were just added. Try again.")
    except csv_io.CsvError as e:
        raise ApiError(e.status, str(e))
    return 200, result


def campaign_people_preview(conn, params, body, campaign_id: int):
    _campaign_owned(conn, campaign_id)
    text = body.get("csv")
    if not isinstance(text, str):
        raise ApiError(400, "'csv' is required")
    try:
        return 200, csv_io.preview_people_csv(text)
    except csv_io.CsvError as e:
        raise ApiError(e.status, str(e))


def campaign_people_import(conn, params, body, campaign_id: int):
    _campaign_owned(conn, campaign_id)
    import sqlite3
    text = body.get("csv")
    if not isinstance(text, str):
        raise ApiError(400, "'csv' is required")
    has_header = body.get("has_header", None)
    if has_header is not None and type(has_header) is not bool:
        raise ApiError(400, "'has_header' must be true or false")
    if "mapping" not in body:
        raise ApiError(400, "'mapping' is required")
    mapping = body.get("mapping")
    skip_other = _opt_bool(body, "skip_other_campaigns", True)
    dry_run = _opt_bool(body, "dry_run", False)
    try:
        result = csv_io.prepare_people_import(
            conn, campaign_id, text, has_header, mapping,
            skip_other_campaigns=skip_other, dry_run=dry_run)
    except csv_io.CsvError as e:
        raise ApiError(e.status, str(e))
    except sqlite3.IntegrityError:
        raise ApiError(409, "Those people were just added. Try again.")
    return 200, result


def campaign_preview_post(conn, params, body, campaign_id: int):
    _campaign_owned(conn, campaign_id)
    subject = body.get("subject", "")
    body_text = body.get("body", "")
    if not isinstance(subject, str) or not isinstance(body_text, str):
        raise ApiError(400, "'subject' and 'body' must be strings")
    contact_id = body.get("contact_id")
    if contact_id is not None and type(contact_id) is not int:
        raise ApiError(400, "'contact_id' must be an integer")
    try:
        return 200, models.preview_unsaved_message(
            conn, campaign_id, subject, body_text, contact_id)
    except KeyError:
        raise ApiError(404, "contact not found in this campaign")
    except ValueError as e:
        raise ApiError(400, str(e))


def campaign_person_remove(conn, params, body, campaign_id: int, contact_id: int):
    """Out of this campaign only; the contact is kept."""
    try:
        return 200, {"stopped": models.remove_from_campaign(conn, campaign_id, contact_id)}
    except KeyError:
        raise ApiError(404, "that person is not in this campaign")


def campaign_person_add_back(conn, params, body, campaign_id: int, contact_id: int):
    try:
        return 200, {"restored": models.add_back_to_campaign(conn, campaign_id, contact_id)}
    except KeyError:
        raise ApiError(404, "that person was not removed from this campaign")


def campaign_followups(conn, params, body, campaign_id: int):
    """The exact later emails for everyone in the campaign (see followup_plan)."""
    from . import mailboxes
    camp = models.get_campaign(conn, campaign_id)
    if not camp:
        raise ApiError(404, "campaign not found")
    return 200, {"items": models.followup_plan(conn, campaign_id),
                 "replies_seen": mailboxes.replies_seen(
                     conn, camp.get("owner_email"),
                     from_email=camp.get("from_email"))}


def campaign_followups_approve(conn, params, body, campaign_id: int):
    if not models.get_campaign(conn, campaign_id):
        raise ApiError(404, "campaign not found")
    raw = body.get("items")
    if not isinstance(raw, list) or not raw or len(raw) > 5000:
        raise ApiError(400, "'items' must be a list of 1 to 5000 follow-ups")
    items = []
    for i in raw:
        if not (isinstance(i, dict) and type(i.get("contact_id")) is int
                and type(i.get("step")) is int and isinstance(i.get("recipient"), str)
                and isinstance(i.get("key"), str)):
            raise ApiError(400, "each follow-up needs contact_id, step, recipient and key")
        items.append((i["contact_id"], i["step"], i["recipient"], i["key"]))
    return 200, models.approve_followups(conn, campaign_id, items)


def campaign_followups_withdraw(conn, params, body, campaign_id: int):
    if not models.get_campaign(conn, campaign_id):
        raise ApiError(404, "campaign not found")
    return 200, {"withdrawn": models.withdraw_followups(conn, campaign_id)}


def campaign_preview(conn, params, body, campaign_id: int):
    """Read-only render of the offer a contact would receive (no draft)."""
    cid_raw = params.get("contact_id")
    contact_id = int(cid_raw) if cid_raw not in (None, "") else None
    step = _id_param(params, "step") or _id_param(params, "step_number") or 1
    try:
        return 200, models.preview_message(conn, campaign_id, contact_id, step)
    except KeyError:
        raise ApiError(404, "campaign not found")
    except (ValueError, TypeError) as e:
        raise ApiError(400, str(e))


def campaign_create(conn, params, body):
    name = req_str(body, "name", max_key="campaign_name")
    from_email = opt_str(body, "from_email")
    if from_email and "@" not in from_email:
        raise ApiError(400, "'from_email' must contain '@'")
    tz = opt_str(body, "timezone") or config.DEFAULTS["timezone"]
    if not timezones.is_valid_zone(tz):
        raise ApiError(400, f"'timezone' is not a known IANA zone: {tz}")
    cid = models.create_campaign(conn, {
        "name": name,
        "from_name": opt_str(body, "from_name"),
        "from_email": from_email,
        "daily_limit": opt_int(body, "daily_limit", lo=1, hi=2000) or config.DEFAULTS["daily_limit"],
        "quiet_start": opt_str(body, "quiet_start") or config.DEFAULTS["quiet_start"],
        "quiet_end": opt_str(body, "quiet_end") or config.DEFAULTS["quiet_end"],
        "timezone": tz,
    })
    if isinstance(body.get("steps"), list):
        _validate_steps(body["steps"])
        models.set_steps(conn, cid, body["steps"])
    return 200, {"id": cid,
                 "sender_warning": models.sender_domain_warning(conn, from_email)}


def _validate_steps(steps) -> None:
    if not isinstance(steps, list) or not (1 <= len(steps) <= 10):
        raise ApiError(400, "campaign needs 1-10 steps")
    for i, s in enumerate(steps, 1):
        if not isinstance(s, dict):
            raise ApiError(400, f"step {i} must be an object")
        subj = s.get("subject", "")
        body_ = s.get("body", "")
        if len(subj) > LIMITS["subject"]:
            raise ApiError(400, f"step {i} subject exceeds {LIMITS['subject']} chars")
        if len(body_) > LIMITS["body"]:
            raise ApiError(400, f"step {i} body exceeds {LIMITS['body']} chars")
        wd = s.get("wait_days", 0)
        if not isinstance(wd, int) or not (0 <= wd <= 90):
            raise ApiError(400, f"step {i} wait_days must be 0-90")


def campaign_update(conn, params, body, campaign_id: int):
    existing = models.get_campaign(conn, campaign_id)
    if not existing:
        raise ApiError(404, "campaign not found")
    data: dict = {}
    if "name" in body:
        data["name"] = req_str(body, "name", max_key="campaign_name")
    for k in ["from_name", "from_email", "quiet_start", "quiet_end"]:
        if k in body:
            data[k] = opt_str(body, k)
    if "timezone" in body:
        tz = opt_str(body, "timezone") or config.DEFAULTS["timezone"]
        if not timezones.is_valid_zone(tz):
            raise ApiError(400, f"'timezone' is not a known IANA zone: {tz}")
        data["timezone"] = tz
    if "daily_limit" in body:
        data["daily_limit"] = opt_int(body, "daily_limit", lo=1, hi=2000)
    if "approval_required" in body:
        data["approval_required"] = 1 if body["approval_required"] else 0
    if "status" in body:
        if body["status"] not in ("draft", "active", "paused", "completed"):
            raise ApiError(400, "status must be draft|active|paused|completed")
        data["status"] = body["status"]
    models.update_campaign(conn, campaign_id, data)
    if isinstance(body.get("steps"), list):
        _validate_steps(body["steps"])
        models.set_steps(conn, campaign_id, body["steps"])
        models.reopen_if_unfinished(conn, campaign_id)
    effective_from = data["from_email"] if "from_email" in data \
        else existing.get("from_email")
    return 200, {"ok": True,
                 "sender_warning": models.sender_domain_warning(conn, effective_from)}


def campaign_delete(conn, params, body, campaign_id: int):
    models.delete_campaign(conn, campaign_id)
    return 200, {"ok": True}


def campaign_generate(conn, params, body, campaign_id: int):
    step = opt_int(body, "step_number", lo=1, hi=10) or 1
    ids = body.get("contact_ids")
    if ids is not None and not (isinstance(ids, list) and
                                all(isinstance(i, int) for i in ids) and
                                len(ids) <= 5000):
        raise ApiError(400, "'contact_ids' must be a list of integers (max 5000)")
    audience = body.get("audience")
    if audience not in (None, "", "all"):
        raise ApiError(400, "'audience' must be 'all' or omitted")
    everyone = audience == "all"
    try:
        result = models.generate_messages(conn, campaign_id,
                                          contact_ids=ids, step_number=step,
                                          everyone=everyone)
    except KeyError:
        raise ApiError(404, "campaign not found")
    except ValueError as e:
        raise ApiError(400, str(e))
    result["note"] = "Drafts were created in pending_approval (approval-by-default)."
    return 200, result


def _resolve_live_send_fn(conn, from_email=None):
    """Return (send_fn, via) for a real send from the acting member, matching
    the autonomous worker's preference order so the UI and the worker never
    disagree about whether a send is live:
      1. a sending domain connected to a verified email provider
         (Resend/Postmark) — sends via the provider API;
      2. the member's verified SMTP mailbox;
      3. the env mailbox, only when OUTREACH_SEND_LIVE is on.
    Otherwise raise ApiError(400). Shared by the single-campaign send and the
    batch approve-and-send."""
    from . import mailer, mailboxes, worker
    owner = models.current_actor()
    # Prefer a provider-connected domain, exactly like the worker — otherwise a
    # member who connected Resend/Postmark (but no SMTP mailbox) could not send
    # for real from the UI even though the worker could.
    prov = worker._provider_sender_for(conn, owner, from_email) if owner else None
    if prov is not None:
        return prov  # (send_fn, "<provider> <from_email>")
    sender = mailboxes.default_sender(conn, owner) if owner else None
    if sender is not None:
        st = mailboxes.smtp_settings(conn, owner, sender["id"])

        def send_fn(to_email, subject, body_text, from_email=None,
                    from_name=None, message_id=None):
            mailer.send(to_email, subject, body_text, from_email=from_email,
                        from_name=from_name, message_id=message_id, settings=st)
        return send_fn, sender["from_email"]
    if not mailer.is_live():
        raise ApiError(400, "Connect a sending domain to an email provider "
                            "(Resend/Postmark) or verify a mailbox under "
                            "\u201cMy Mailbox\u201d before sending live.")
    return mailer.send, "the configured mailbox"


def _owner_has_reply_source(conn, owner: str | None) -> bool:
    if not owner:
        return False
    from . import mailboxes
    try:
        if any(o == owner for o, _ in mailboxes.verified_imap_boxes(conn)):
            return True
    except Exception:
        pass
    try:
        row = conn.execute(
            "SELECT 1 FROM sending_domains WHERE "
            "(LOWER(IFNULL(owner_email,''))=LOWER(?) OR owner_email IS NULL) "
            "AND " + models.reply_source_condition() + " LIMIT 1",
            (owner,)).fetchone()
        return row is not None
    except Exception:
        return False


def _check_replies_before_live_send(conn, campaign: dict) -> bool:
    """Before a manual live send, if due approved/scheduled follow-ups exist
    and the owner has a reply source connected, check replies first. Returns
    True when follow-ups must be held because the check failed."""
    if not campaign:
        return False
    owner = campaign.get("owner_email") or ""
    if not owner:
        return False
    try:
        if not models.has_due_followups(conn, campaign["id"]):
            return False
    except Exception:
        return False
    if not _owner_has_reply_source(conn, owner):
        return False
    from . import replies
    try:
        summary, failed = replies.check_owner(conn, owner)
    except Exception as e:
        try:
            models.log_event(
                conn, "reply_check_error",
                f"manual send reply check failed for campaign {campaign['id']}",
                entity=f"campaign:{campaign['id']}",
                meta={"error": str(e)[:300]})
        except Exception:
            pass
        return True
    key = owner.strip().lower()
    if any(o is None for o in failed):
        return True
    if any((o or "").strip().lower() == key for o in failed):
        return True
    return bool(summary.get("error"))


def campaign_review(conn, params, body, campaign_id: int):
    """The one review screen's data: auto-draft any missing step-1 drafts for
    eligible contacts, then return every pending/approved draft with the EXACT
    sender, recipient, subject, body and the content revision the reviewer must
    approve against. Drafting is idempotent (skips contacts that already have a
    draft for the step), so opening the screen never duplicates."""
    campaign = models.get_campaign(conn, campaign_id)
    if not campaign:
        raise ApiError(404, "campaign not found")
    step = opt_int(body, "step_number", lo=1, hi=10) or 1
    ids = body.get("contact_ids")
    if ids is not None and not (isinstance(ids, list)
                                and all(isinstance(i, int) for i in ids)
                                and len(ids) <= 5000):
        raise ApiError(400, "'contact_ids' must be a list of integers (max 5000)")
    audience = body.get("audience")
    if audience not in (None, "", "all"):
        raise ApiError(400, "'audience' must be 'all' or omitted")
    everyone = audience == "all"
    # Target a contact list / folder: resolve it to this campaign's audience.
    lid = opt_int(body, "list_id", lo=1)
    if lid and ids is None:
        try:
            ids = models.contact_ids_in_list(conn, lid)
        except KeyError:
            raise ApiError(404, "list not found")
        if not ids:
            c0 = models.get_campaign(conn, campaign_id) or {}
            return 200, {"campaign_id": campaign_id,
                         "from_name": c0.get("from_name") or "",
                         "from_email": c0.get("from_email") or "",
                         "drafted": 0, "items": [], "ai_written": 0,
                         "ai_failed": 0, "ai_enabled": False,
                         "note": "that list has no contacts yet"}
    from . import drafter
    use_ai = bool(body.get("use_ai")) and drafter.is_enabled(conn)
    try:
        drafted = models.generate_messages(conn, campaign_id, contact_ids=ids,
                                           step_number=step, use_ai=use_ai,
                                           everyone=everyone)
    except ValueError as e:
        raise ApiError(400, str(e))
    sel = set(ids) if ids is not None else None
    msgs = models.list_messages(conn, campaign_id=campaign_id, limit=100000)
    reviewable = [m for m in msgs
                  if m["status"] in ("pending_approval", "approved")
                  and (m.get("step_number") == step)
                  and (sel is None or m.get("contact_id") in sel)]
    items = [{
        "id": m["id"],
        "revision": m["revision"],
        "status": m["status"],
        "recipient": (m.get("email") or "").strip().lower(),
        "subject": m["subject"],
        "body": m["body"],
        "contact_name": f"{m.get('first_name','')} {m.get('last_name','')}".strip(),
    } for m in reviewable]
    return 200, {
        "campaign_id": campaign_id,
        "from_name": campaign.get("from_name") or "",
        "from_email": campaign.get("from_email") or "",
        "drafted": drafted.get("created", 0),
        "ai_enabled": drafter.is_enabled(conn),
        "ai_written": drafted.get("ai_written", 0),
        "ai_failed": drafted.get("ai_failed", 0),
        "skipped": drafted.get("skipped", []),
        "items": items,
    }


def campaign_approve_send(conn, params, body, campaign_id: int, max_send=None):
    """One-click batch: approve exactly the reviewed items (each bound to the
    revision + recipient the reviewer saw) and then dispatch.

    * Any item whose content revision or recipient changed since the review
      screen loaded is HELD (not approved) and reported under held_review —
      the rest of the batch still proceeds. This preserves the permanent
      approval invariant.
    * Only the approved items are dispatched; other approved mail in the
      campaign is not part of this decision and stays where it is.
    * A live batch with no working sender is refused before anything is
      approved.
    * live=true actually sends over SMTP (member's verified mailbox or env);
      live=false is a labeled simulation. In simulation, auto=true approves the
      current drafts hands-free (no per-item revisions needed) for testing.
    * Suppression, quiet-hours and daily-limit checks are enforced by the send
      pass exactly as in the single-campaign send.
    """
    from . import mailer
    campaign = models.get_campaign(conn, campaign_id)
    if not campaign:
        raise ApiError(404, "campaign not found")
    live = bool(body.get("live"))
    auto = bool(body.get("auto"))
    items = body.get("items")

    if auto:
        if live:
            raise ApiError(400, "auto-approval is simulation-only; a live send "
                                "requires the reviewed batch")
        # Build the batch from current pending drafts at their current revision
        # and recipient — hands-free simulation.
        msgs = models.list_messages(conn, campaign_id=campaign_id, limit=100000)
        items = [{"id": m["id"], "expected_revision": m["revision"],
                  "expected_recipient": (m.get("email") or "").strip().lower()}
                 for m in msgs if m["status"] == "pending_approval"]
    if not isinstance(items, list) or not items:
        raise ApiError(400, "'items' must be a non-empty list of drafts to "
                            "approve (or set auto=true in simulation)")
    if len(items) > 5000:
        raise ApiError(400, "too many items in one batch (max 5000)")

    batch = []
    for it in items:
        if not isinstance(it, dict):
            raise ApiError(400, "each item must be an object")
        mid = opt_int(it, "id", lo=1, hi=10 ** 12)
        rev = opt_int(it, "expected_revision", lo=1, hi=10 ** 9)
        rcpt = opt_str(it, "expected_recipient")
        if mid is None or rev is None or not rcpt:
            raise ApiError(400, "each item needs id, expected_revision, "
                                "expected_recipient")
        batch.append((mid, rev, rcpt))

    send_fn = None
    via = None
    if live:
        send_fn, via = _resolve_live_send_fn(conn, campaign.get("from_email"))
    approved, held_review = models.approve_batch(conn, campaign_id, batch)
    hold_followups = False
    if live and send_fn is not None:
        hold_followups = _check_replies_before_live_send(conn, campaign)
    try:
        result = models.run_send_simulation(
            conn, campaign_id, send_fn=send_fn, max_send=max_send,
            only_ids=None if auto else set(approved),
            hold_followups=hold_followups)
    except KeyError:
        raise ApiError(404, "campaign not found")
    except mailer.MailerError as e:
        raise ApiError(502, str(e))

    result["approved"] = approved
    result["held_review"] = held_review
    if live:
        result["note"] = (f"LIVE — {result['sent']} message(s) sent via {via}. "
                          f"{len(held_review)} held (changed since review).")
        models.log_event(conn, "send_live",
                         f"batch campaign {campaign_id}: {result['sent']} live "
                         f"send(s) via {via}", entity=f"campaign:{campaign_id}",
                         meta={"simulated": False, "batch": True})
    else:
        result["note"] = (f"SIMULATION ONLY — {result['sent']} would-send; no "
                          f"email left this machine. "
                          f"{len(held_review)} held (changed since review).")
        models.log_event(conn, "send_simulated",
                         f"batch campaign {campaign_id}: {result['sent']} "
                         f"simulated", entity=f"campaign:{campaign_id}",
                         meta={"simulated": True, "batch": True})
    return 200, result


def campaign_retry(conn, params, body, campaign_id: int):
    """Queue failed emails again: the ones in ``ids``, or all of them."""
    ids = body.get("ids")
    if ids is not None and (not isinstance(ids, list) or any(type(i) is not int for i in ids)):
        raise ApiError(400, "'ids' must be a list of message ids")
    try:
        return 200, {"retried": models.retry_failed(conn, campaign_id, ids)}
    except KeyError:
        raise ApiError(404, "campaign not found")


def message_confirm_sent(conn, params, body, message_id: int):
    """The member checked: an unconfirmed email did reach the mail service."""
    try:
        models.confirm_sent(conn, message_id)
    except KeyError:
        raise ApiError(404, "message not found")
    except models.StaleReviewError as e:
        raise ApiError(409, str(e))
    return 200, {"ok": True}


def campaign_simulate_send(conn, params, body, campaign_id: int):
    """Explicitly a simulation. Sends nothing; flips approved->sent locally."""
    try:
        result = models.run_send_simulation(conn, campaign_id)
    except KeyError:
        raise ApiError(404, "campaign not found")
    result["note"] = ("SIMULATION ONLY — no email left this machine. "
                      "Message statuses were updated locally.")
    models.log_event(conn, "send_simulated",
                     f"campaign {campaign_id}: {result['sent']} simulated send(s)",
                     entity=f"campaign:{campaign_id}", meta={"simulated": True})
    return 200, result


def campaign_send(conn, params, body, campaign_id: int):
    """Live send: actually transmits approved messages over SMTP.

    Sends from the acting member's OWN connected + SMTP-verified mailbox (My
    Mailbox) — no deployment env switch needed. If the member has no verified
    mailbox, it falls back to the env main mailbox only when that is configured
    AND OUTREACH_SEND_LIVE is on; otherwise it refuses with a clear message.
    Every other safeguard — approval evidence, recipient binding, suppression,
    daily limit, quiet hours — is enforced by the same dispatch pass; only
    messages that pass all of them are sent.
    """
    from . import mailer
    campaign = models.get_campaign(conn, campaign_id)
    if not campaign:
        raise ApiError(404, "campaign not found")
    send_fn, via = _resolve_live_send_fn(conn, campaign.get("from_email"))
    hold_followups = _check_replies_before_live_send(conn, campaign)
    try:
        result = models.run_send_simulation(
            conn, campaign_id, send_fn=send_fn,
            hold_followups=hold_followups)
    except KeyError:
        raise ApiError(404, "campaign not found")
    except mailer.MailerError as e:
        raise ApiError(502, str(e))
    result["note"] = (f"LIVE — {result['sent']} message(s) were actually sent "
                      f"via {via}.")
    models.log_event(conn, "send_live",
                     f"campaign {campaign_id}: {result['sent']} live send(s) via {via}",
                     entity=f"campaign:{campaign_id}", meta={"simulated": False})
    return 200, result


def _id_param(params: dict, name: str):
    raw = params.get(name)
    if not raw:
        return None
    if not raw.isascii() or not raw.isdigit() or len(raw) > 18:
        raise ApiError(400, f"'{name}' must be a number")
    return int(raw)


def messages_list(conn, params, body):
    cid = _id_param(params, "campaign_id")
    msgs = models.list_messages(conn, status=params.get("status", ""), campaign_id=cid)
    if cid and msgs:
        campaign = models.get_campaign(conn, cid)
        if campaign:
            models.add_send_issues(conn, msgs, campaign["owner_email"])
            models.add_waiting(conn, msgs, campaign)
    return 200, {"messages": msgs}


def message_get(conn, params, body, message_id: int):
    m = models.get_message(conn, message_id)
    if not m:
        raise ApiError(404, "message not found")
    return 200, m


def _expected_revision(body: dict) -> int:
    rev = opt_int(body, "expected_revision", lo=1, hi=10 ** 9)
    if rev is None:
        raise ApiError(400, "'expected_revision' is required — reload the "
                            "review queue and retry")
    return rev


def message_update(conn, params, body, message_id: int):
    m = models.get_message(conn, message_id)
    if not m:
        raise ApiError(404, "message not found")
    subject = req_str(body, "subject")
    body_text = body.get("body")
    if not isinstance(body_text, str) or not body_text.strip():
        raise ApiError(400, "'body' is required")
    if len(subject) > LIMITS["subject"] or len(body_text) > LIMITS["body"]:
        raise ApiError(400, "subject or body exceeds length limits")
    rev = _expected_revision(body)
    try:
        models.update_message_content(conn, message_id, subject, body_text, rev)
    except models.StaleReviewError as e:
        raise ApiError(409, str(e))
    return 200, {"ok": True}


def ai_key_get(conn, params, body):
    """Display-safe status of the acting member's AI key — never the plaintext."""
    from . import drafter
    return 200, drafter.profiles_status(conn, models.current_actor())


def ai_key_set(conn, params, body):
    """Store the acting member's own Anthropic API key (encrypted). The key is
    write-only: it is never returned by any endpoint."""
    from . import drafter
    # A blank key is allowed only to change provider/model on an existing key;
    # set_key enforces that a first-time setup must include a key.
    key = opt_str(body, "api_key") or ""
    model = opt_str(body, "model")
    provider = opt_str(body, "provider")
    try:
        if "profile_id" in body:
            drafter.select_profile(conn, models.current_actor(), opt_int(body, "profile_id", lo=1, hi=2**53))
        else:
            drafter.set_key(conn, models.current_actor(), key, model=model, provider=provider,
                            add=body.get("add") is True)
    except drafter.DraftError as e:
        raise ApiError(400, str(e))
    return 200, drafter.profiles_status(conn, models.current_actor())


def ai_key_delete(conn, params, body):
    """Remove the acting member's stored AI key."""
    from . import drafter
    drafter.clear_key(conn, models.current_actor())
    return 200, dict(drafter.profiles_status(conn, models.current_actor()), ok=True)


def ai_models(conn, params, body):
    """List the REAL models the provider offers for a key, so the picker never
    shows a model that gets rejected. Uses a just-entered key if given, else the
    member's saved key. The key is used only for this call and never returned."""
    from . import drafter
    owner = models.current_actor()
    saved_key, _model, saved_provider = drafter._key_and_model(conn, owner)
    provider = opt_str(body, "provider") or saved_provider
    key = opt_str(body, "api_key")
    if provider not in drafter._PROVIDERS or (not key and saved_key and provider != saved_provider):
        raise ApiError(400, "enter an API key for this provider")
    key = key or saved_key
    if not key:
        raise ApiError(400, "enter or save an API key to load its models")
    try:
        got = drafter.list_models(provider, key)
    except drafter.DraftError as e:
        raise ApiError(502, str(e))
    return 200, {"provider": provider, "models": got}


def enrich_key_get(conn, params, body):
    """Display-safe status of the acting member's people-enrichment provider
    key — never the plaintext."""
    from . import peoplefinder
    return 200, peoplefinder.key_status(conn, models.current_actor())


def enrich_key_set(conn, params, body):
    """Store the acting member's own enrichment-provider API key (encrypted,
    write-only). A blank key only changes the provider on an existing key."""
    from . import peoplefinder
    key = opt_str(body, "api_key") or ""
    provider = opt_str(body, "provider")
    try:
        peoplefinder.set_key(conn, models.current_actor(), key,
                             provider=provider or None)
    except peoplefinder.ProviderError as e:
        raise ApiError(400, str(e))
    return 200, peoplefinder.key_status(conn, models.current_actor())


def enrich_key_delete(conn, params, body):
    """Remove the acting member's stored enrichment-provider key."""
    from . import peoplefinder
    peoplefinder.clear_key(conn, models.current_actor())
    return 200, {"ok": True, "configured": False}


def _only_match(rows, name, kind):
    """The one row with this name. Two with the same name could each be the one
    the member means, so that is reported instead of guessed."""
    matches = [r for r in rows if (r.get("name") or "").strip().lower() == name]
    if len(matches) > 1:
        raise ApiError(409, f"There are {len(matches)} {kind}s called "
                            f"“{matches[0]['name']}”. Rename one, or tell me which you mean.")
    return matches[0] if matches else None


def _resolve_list(conn, a):
    """Find the target list by id, else by its unique name. Lists created
    earlier in the same turn arrive with their id (see nova._bind)."""
    lid = a.get("list_id")
    if isinstance(lid, int):
        found = models.get_contact_list(conn, lid)
        if found:
            return found
    name = (a.get("list_name") or "").strip().lower()
    if name:
        return _only_match(models.list_contact_lists(conn), name, "list")
    return None


def _resolve_campaign(conn, a):
    """Find the target campaign by id, else by its unique name."""
    cid = a.get("campaign_id")
    if isinstance(cid, int):
        found = models.get_campaign(conn, cid)
        if found:
            return found
    name = (a.get("campaign_name") or "").strip().lower()
    if name:
        return _only_match(models.list_campaigns(conn), name, "campaign")
    return None


def _miss(text, status="failed"):
    """A Nova step that changed nothing, and why."""
    return {"status": status, "text": text}


def _nova_people(conn, cid, a):
    """The contacts a draft step names, adding any new address the member typed.
    Asking for someone by name also undoes an earlier removal from the campaign.
    Explicit people are also recorded in campaign_people via the shared adding
    function. Returns (contact ids, addresses added, addresses that can't be
    used, new addresses skipped as suppressed)."""
    from . import verify
    explicit_ids = [i for i in a.get("contact_ids") or [] if isinstance(i, int)]
    emails = list(a.get("emails") or [])
    added, unusable, new_rows, suppressed = [], [], [], []
    campaign = models.get_campaign(conn, cid) or {}
    sup_emails, sup_domains = models.suppression_sets(conn, campaign.get("owner_email"))
    known = {}
    if emails:
        known = {(c.get("email") or "").strip().lower(): c["id"]
                 for c in models.list_contacts(conn, limit=100000) if c.get("email")}
    seen_new = set()
    for email in emails:
        norm = (email or "").strip().lower() if isinstance(email, str) else ""
        if not norm or norm in known or norm in seen_new:
            continue
        if verify.classify(norm).status == "invalid":
            unusable.append(email)
            continue
        if scheduler.is_suppressed(norm, sup_emails, sup_domains):
            suppressed.append(norm)
        # "lee.smith@" is Lee. Anything less clear is left blank, and the
        # email then greets them with "there".
        parts = re.split(r"[._+-]", norm.split("@")[0])
        name = parts[0].capitalize() if (
            len(parts) > 1 and parts[0].isalpha() and len(parts[0]) > 1
            and parts[0] not in verify.ROLE_LOCAL_PARTS) else ""
        new_rows.append({"email": norm, "first_name": name})
        seen_new.add(norm)
    back = {known.get(b) if isinstance(b, str) else b for b in a.get("bring_back") or []}
    for i in models.removed_ids(conn, cid).intersection(back):
        if i is not None:
            models.add_back_to_campaign(conn, cid, i)
    record_ids = list(explicit_ids) + [
        known[(e or "").strip().lower()] for e in emails
        if isinstance(e, str) and (e or "").strip().lower() in known]
    if record_ids or new_rows:
        models.add_people_to_campaign(
            conn, cid, rows=new_rows, contact_ids=record_ids or None,
            skip_other_campaigns=False, source="line")
    after = {}
    if emails:
        after = {(c.get("email") or "").strip().lower(): c["id"]
                 for c in models.list_contacts(conn, limit=100000) if c.get("email")}
    ids = [int(i) for i in explicit_ids]
    for email in emails:
        norm = (email or "").strip().lower() if isinstance(email, str) else ""
        if norm in after:
            ids.append(after[norm])
            if norm not in known and norm not in added:
                added.append(norm)
    # Never let an id the shared add reported as not_found reach drafting.
    ids = models._owned_contact_ids(conn, list(dict.fromkeys(ids)))
    return ids, added, unusable, suppressed


def _nova_edit(conn, a, camp):
    """edit_step / edit_draft for Nova, through the same checks as the editor."""
    cid, cname, changes = camp["id"], camp.get("name") or "", a["changes"]
    if a["type"] == "edit_step":
        number = a["step_number"]
        old = next((s for s in models.get_campaign(conn, cid)["steps"]
                    if s["step_number"] == number), None)
        if not old:
            return _miss(f"“{cname}” has no step {number}. Nothing changed.")
        new = dict(old, **changes)
        _validate_steps([new])
        conn.execute("UPDATE sequence_steps SET subject=?,body=?,wait_days=? "
                     "WHERE campaign_id=? AND step_number=?",
                     (new["subject"], new["body"], new["wait_days"], cid, number))
        dbmod.safe_commit(conn)
        done = models.refresh_template_drafts(conn, cid, number, old)
        return (f"Updated step {number} of “{cname}”." +
                (f" {done} pending draft{'s' if done != 1 else ''} now use the new wording."
                 if done else ""))
    rows = [m for m in models.list_messages(conn, campaign_id=cid, limit=100000)
            if m["contact_id"] == a["contact_id"]
            and m["status"] in ("pending_approval", "approved", "scheduled")
            and a.get("step_number") in (None, m["step_number"])]
    if not rows:
        return _miss(f"There is no unsent draft for that contact in “{cname}”. Nothing changed.")
    if len(rows) > 1:
        return _miss("That contact has several unsent drafts. Which step should I edit?")
    m = rows[0]
    message_update(conn, {}, {"subject": changes.get("subject", m["subject"]),
                              "body": changes.get("body", m["body"]),
                              "expected_revision": m["revision"]}, m["id"])
    return f"Updated the draft to {m.get('email') or 'that contact'}. It needs your approval before it sends."


def _nova_edit_contact(conn, a):
    fields = dict(a["fields"])
    contact = models.get_contact(conn, a["contact_id"])
    if not contact:
        return _miss("I couldn't find that contact. Nothing changed.")
    email = fields.get("email", "").lower()
    if email and any((c.get("email") or "").lower() == email and c["id"] != contact["id"]
                     for c in models.list_contacts(conn, limit=100000)):
        return _miss(f"Another contact already uses {email}. Nothing changed.")
    company = fields.pop("company_name", None)
    if company:
        match = next((c for c in models.list_companies(conn)
                      if (c.get("name") or "").strip().lower() == company.lower()), None)
        fields["company_id"] = match["id"] if match else models.upsert_company(
            conn, {"name": company})
    contact_update(conn, {}, fields, contact["id"])
    return (f"Updated {a.get('contact_name') or 'the contact'}. "
            "Existing drafts keep their current wording.")


def _draft_note(conn, cid, cname, lst, r, made_step, refreshed, chosen=0):
    """Say exactly who was drafted for, and why anyone was left out."""
    made = r.get("drafted", 0)
    scope = (f" using the list “{lst['name']}”" if lst else
             f" for the {'person' if chosen == 1 else f'{chosen} people'} you chose" if chosen
             else " from all contacts")
    lead = "Created a starter step 1 (edit it anytime). " if made_step else ""
    if not made and not r["items"]:
        text = (f"{'Created a starter step 1, but no ' if made_step else 'No '}drafts for "
                f"“{cname}”{scope} — no eligible recipients (add contacts or pick a list).")
    elif made:
        text = (f"{lead}Drafted {made} email{'s' if made != 1 else ''} for “{cname}”{scope} "
                "— waiting for your approval.")
    else:
        text = f"{lead}“{cname}” already has drafts for everyone eligible{scope}."
    skipped = r.get("skipped") or []
    existing = sum(s["reason"] == "already_exists" for s in skipped)
    if made and existing:
        text += f" {existing} already had a draft or email."
    for reason, why in (("suppressed", "on your do-not-email list"),
                        ("no_email", "missing an email address"),
                        ("removed", "removed from this campaign"),
                        ("duplicate_email", "with an email already used by another contact")):
        ids = [s["contact_id"] for s in skipped if s["reason"] == reason]
        if ids:
            people = [models.get_contact(conn, i) or {} for i in ids[:3]]
            names = ", ".join(p.get("email") or p.get("first_name") or "a contact" for p in people)
            text += f" Skipped {len(ids)} {why}: {names}{'…' if len(ids) > 3 else ''}."
    if refreshed:
        text += f" Refreshed {refreshed} earlier draft{'s' if refreshed != 1 else ''}."
    if lst:
        members = set(models.contact_ids_in_list(conn, lst["id"]))
        outside = sum(m["status"] == "pending_approval" and m["contact_id"] not in members
                      for m in models.list_messages(conn, campaign_id=cid, limit=100000))
        if outside:
            text += (f" {outside} earlier draft{'s are' if outside != 1 else ' is'} for people "
                     "outside this list.")
    return text + (" Say “show drafts” to review them here." if r["items"] else "")


def _run_nova_action(conn, a, client_tz=None):
    """Carry out ONE Nova action in the acting member's scope. Returns what
    happened: a sentence when it worked, or a dict with a status and extras.
    Actions that need approval only get here through nova.py's proposals, which
    also handle sending."""
    t = a.get("type")
    if t == "add_domain":
        domain_create(conn, {}, {"domain": a["domain"]})
        return (f"Saved sending domain {a['domain']}. It is not verified yet. "
                "Connect your email provider under Sending domains, publish its DNS "
                "records at your DNS host, then ask me to verify the domain. "
                "Keep API keys and passwords in the secure settings form.")
    if t == "verify_domain":
        row = conn.execute(
            "SELECT id FROM sending_domains WHERE domain=? AND "
            "(owner_email=? OR owner_email IS NULL)",
            (a["domain"], models.current_actor())).fetchone()
        if row is None:
            raise ApiError(404, "domain not found")
        _, result = domain_verify(conn, {}, {}, row["id"])
        if result.get("connected"):
            return f"DNS verified for {a['domain']}. Connect a sending provider or verified mailbox before sending."
        return (f"DNS is not verified for {a['domain']}. Check the SPF, DKIM and "
                "DMARC records from your provider at your DNS host, allow time for "
                "DNS propagation, then ask me to check again. No email was sent.")
    if t == "create_list":
        _, r = list_create(conn, {}, {"name": a["name"]})
        return {"text": f"Created the list \u201c{a['name']}\u201d.", "list_id": r["id"]}
    if t == "rename_list":
        models.rename_contact_list(conn, a["list_id"], a["name"])
        return f"Renamed the list to \u201c{a['name']}\u201d."
    if t == "delete_list":
        models.delete_contact_list(conn, a["list_id"])
        return f"Deleted the list \u201c{a['list_name']}\u201d."
    if t == "add_to_list":
        lst = _resolve_list(conn, a)
        if not lst:
            return _miss(f"I couldn't find a list called \u201c{a.get('list_name') or ''}\u201d "
                         f"to add contacts to \u2014 nothing was added.")
        lid, name = lst["id"], lst.get("name") or a.get("list_name") or ""
        if a.get("all"):
            ids = [c["id"] for c in models.list_contacts(conn, limit=100000)]
        elif a.get("company_id"):
            ids = [c["id"] for c in models.list_contacts(
                conn, company_id=a["company_id"], limit=100000)]
        else:
            ids = a.get("contact_ids") or []
        added = models.add_contacts_to_list(conn, lid, ids) if ids else 0
        total = len(models.contact_ids_in_list(conn, lid))   # verified read-back
        if added:
            return (f"Added {added} contact{'s' if added != 1 else ''} to "
                    f"\u201c{name}\u201d \u2014 it now has {total}.")
        if not ids:
            return _miss(f"No contacts matched, so \u201c{name}\u201d is unchanged "
                    f"(it has {total}).", "unchanged")
        return _miss(f"Those contacts were already on \u201c{name}\u201d \u2014 "
                     f"it still has {total}.", "unchanged")
    if t == "remove_from_list":
        models.remove_contact_from_list(conn, a["list_id"], a["contact_id"])
        return f"Removed that contact from \u201c{a['list_name']}\u201d."
    if t == "remove_from_campaign":
        camp = _resolve_campaign(conn, a)
        try:
            models.remove_from_campaign(conn, camp["id"] if camp else 0, a["contact_id"])
        except KeyError:
            return _miss(f"{a.get('contact_name') or 'That contact'} isn’t in "
                         f"“{a.get('campaign_name') or ''}”, so nothing changed.", "unchanged")
        return (f"Removed {a.get('contact_name') or 'that contact'} from “{camp['name']}”. "
                "They’re still in your contacts, and you can add them back on the campaign page.")
    if t == "create_contact":
        email = (a.get("email") or "").strip().lower()
        if email and any((c.get("email") or "").strip().lower() == email
                         for c in models.list_contacts(conn, limit=100000)):
            # Creating again would blank the details already saved for them.
            return _miss(f"{email} is already in your contacts.", "unchanged")
        contact_create(conn, {}, {k: a[k] for k in
                                  ("first_name", "last_name", "email", "company_id")
                                  if a.get(k)})
        who = (f"{a['first_name']} {a.get('last_name','')}".strip()
               or a.get("email") or "the contact")
        return f"Added {who} to your contacts."
    if t == "edit_contact":
        return _nova_edit_contact(conn, a)
    if t == "delete_contact":
        models.delete_contact(conn, a["contact_id"])
        return f"Deleted the contact {a.get('contact_name') or ''}.".strip()
    if t == "create_campaign":
        _, r = campaign_create(conn, {}, {"name": a["name"], "timezone": client_tz})
        return {"text": f"Created the campaign \u201c{a['name']}\u201d.",
                "campaign_id": r["id"]}
    if t == "rename_campaign":
        campaign_update(conn, {}, {"name": a["name"]}, a["campaign_id"])
        return f"Renamed the campaign to \u201c{a['name']}\u201d."
    if t in ("delete_campaign", "create_first_step", "add_followup", "configure_campaign",
             "edit_step", "edit_draft", "generate_drafts", "show_drafts", "set_campaign_from", "set_campaign_status"):
        camp = _resolve_campaign(conn, a)
        if not camp:
            return _miss(f"I couldn't find a campaign called "
                         f"\u201c{a.get('campaign_name') or ''}\u201d \u2014 nothing changed.")
        cid, cname = camp["id"], camp.get("name") or a.get("campaign_name") or ""
    if t == "delete_campaign":
        models.delete_campaign(conn, cid)
        return f"Deleted the campaign \u201c{cname}\u201d."
    if t == "show_drafts":
        # A count and a link, never the copy: a campaign can hold hundreds.
        n = conn.execute("SELECT COUNT(*) AS n FROM messages WHERE campaign_id=? "
                         "AND status='pending_approval'", (cid,)).fetchone()["n"]
        if not n:
            return _miss(f"No drafts are waiting for review in “{cname}”.", "unchanged")
        many = "" if n == 1 else "s"
        return {"text": f"{n} draft{many} in “{cname}” waiting for your approval. "
                        "Read, edit and approve in Review.",
                "title": f"{n} draft{many} ready",
                "about": f"{cname} · From {camp.get('from_email') or 'not set'}",
                "href": "#/review", "link": "Open Review"}
    if t in ("edit_step", "edit_draft"):
        return _nova_edit(conn, a, camp)
    if t == "configure_campaign":
        campaign_update(conn, {}, a["settings"], cid)
        summary = ", ".join(f"{k.replace('_', ' ')} {scheduler.clock12(v) if k.startswith('quiet_') else v}"
                            for k, v in a["settings"].items())
        return f"Updated “{cname}” ({summary})."
    if t in ("create_first_step", "add_followup"):
        count = len(models.get_campaign(conn, cid)["steps"])
        number = a.get("step_number") or (1 if t == "create_first_step" else count + 1)
        if number <= count:
            return _miss(f"Step {number} already exists for “{cname}”. I left it unchanged.", "unchanged")
        if number != count + 1:
            return _miss(f"Create step {count + 1} first for “{cname}”.")
        _validate_steps([a])
        # Append only. A concurrent edit must never replace an existing step.
        inserted = conn.execute(
            "INSERT INTO sequence_steps (campaign_id,step_number,subject,body,wait_days) "
            "VALUES (?,?,?,?,?) ON CONFLICT(campaign_id,step_number) DO NOTHING",
            (cid, number, a["subject"], a["body"], a.get("wait_days", 0)))
        dbmod.safe_commit(conn)
        if not inserted.rowcount:
            return _miss(f"Step {number} was already added to “{cname}”.", "unchanged")
        models.reopen_if_unfinished(conn, cid)
        return f"Created step {number} for “{cname}” with subject “{a['subject']}”."
    if t == "generate_drafts":
        lst = None
        if a.get("list_id") or a.get("list_name"):
            lst = _resolve_list(conn, a)
            if not lst:     # never widen a missing list to every contact
                return _miss(f"I couldn't find the list “{a.get('list_name') or ''}”, "
                             f"so I drafted nothing for “{cname}”.")
        made_step = False
        if not models.get_campaign(conn, cid)["steps"]:
            # Don't dead-end the user: create a sensible starter step 1 so
            # "create drafts" just works. With AI drafting on, the per-contact
            # drafts are rewritten anyway; either way the user reviews before
            # anything sends, and can edit the step afterward.
            conn.execute(
                "INSERT INTO sequence_steps (campaign_id,step_number,subject,body,wait_days) "
                "VALUES (?,?,?,?,?) ON CONFLICT(campaign_id,step_number) DO NOTHING",
                (cid, 1, "Quick question, {{first_name}}",
                 "Hi {{first_name}},\n\nI’ll keep this short — I came across "
                 "{{company}} and wanted to reach out.\n\nWorth a quick chat?"
                 "\n\n— {{sender_name}}", 0))
            dbmod.safe_commit(conn)
            made_step = True
        refreshed = models.refresh_template_drafts(conn, cid, 1)
        audience = {"list_id": lst["id"] if lst else None}
        left_out = set(a.get("exclude_contact_ids") or [])
        for lid in a.get("exclude_list_ids") or []:
            left_out.update(models.contact_ids_in_list(conn, lid))
        people, added, unusable, suppressed = _nova_people(conn, cid, a)
        chosen = bool(a.get("contact_ids") or a.get("emails"))
        if chosen and not people and not lst:
            if unusable and suppressed:
                return _miss(
                    f"{', '.join(unusable)} isn’t a valid email address, and "
                    f"{', '.join(suppressed)} is on your do-not-email list, "
                    "so I drafted nothing.")
            if suppressed:
                return _miss(f"{', '.join(suppressed)} is on your do-not-email "
                             "list, so I drafted nothing.")
            if unusable:
                return _miss(f"{', '.join(unusable)} isn’t a valid email address, so I drafted nothing. "
                             "What’s the right address?")
            return _miss("No eligible person was added, so I drafted nothing.")
        if chosen or left_out:
            ids = people + (models.contact_ids_in_list(conn, lst["id"]) if lst else
                            [] if chosen else
                            [c["id"] for c in models.list_contacts(conn, limit=100000)])
            audience = {"contact_ids": [i for i in ids if i not in left_out]}
        _, r = campaign_review(conn, {}, audience, cid)
        text = _draft_note(conn, cid, cname, lst, r, made_step, refreshed, len(people))
        if added:
            text += f" Added {', '.join(added)} to your contacts."
        if unusable:
            text += f" Skipped {', '.join(unusable)}: not a valid address."
        if suppressed:
            text += f" Skipped {', '.join(suppressed)}: on your do-not-email list."
        if left_out:
            text += f" Left out {len(left_out)} as you asked."
        made, ready = r.get("drafted", 0), sum(
            i["status"] == "pending_approval" for i in r["items"])
        return {"text": text, "status": "done" if made or made_step or refreshed else "unchanged",
                "title": f"{ready} draft{'s' if ready != 1 else ''} ready" if ready else "",
                "about": cname + (f" · {lst['name']}" if lst else
                                  f" · {len(people)} chosen" if chosen else " · All contacts"),
                "href": "#/review" if ready else f"#/campaign/{cid}",
                "link": "Open Review" if ready else "Open campaign"}
    if t == "set_campaign_from":
        data = {"from_email": a["from_email"]}
        # Never blank a name that is already set, or replace it with a default.
        if a.get("from_name") and not (a.get("default_name") and camp.get("from_name")):
            data["from_name"] = a["from_name"]
        _, r = campaign_update(conn, {}, data, cid)
        warn = r.get("sender_warning") if isinstance(r, dict) else None
        return (f"Set the sender for \u201c{cname}\u201d to {a['from_email']}."
                + (f" Heads up: {warn}" if warn else ""))
    if t == "set_campaign_status":
        data = {"status": a["status"]}
        if a["status"] != "active":
            campaign_update(conn, {}, data, cid)
            return (f"Paused “{cname}”." if a["status"] == "paused"
                    else f"Marked “{cname}” as completed.")
        moved = client_tz and client_tz != "UTC" and camp["timezone"] == "UTC"
        if moved:       # UTC is the untouched default; use the member's own zone
            data["timezone"] = client_tz
        campaign_update(conn, {}, data, cid)
        waiting = conn.execute("SELECT COUNT(*) FROM messages WHERE campaign_id=? "
                               "AND status='pending_approval'", (cid,)).fetchone()[0]
        return (f"Activated “{cname}” — approved emails will send on the next worker run, "
                "outside quiet hours."
                + (f" {waiting} draft{'s' if waiting != 1 else ''} still need your approval "
                   "first." if waiting else "")
                + (f" Timezone set to {client_tz}." if moved else ""))
    if t == "suppress_address":
        suppressions_create(conn, {}, {"email": a["email"], "reason": "nova"})
        return f"{a['email']} is now suppressed \u2014 it will never be emailed."
    return None


def assistant_memory(conn, user_id, method, body):
    """One bounded, versioned notebook per signed-in member and active workspace."""
    scope = (user_id, models.current_actor())
    if method == "GET":
        row = conn.execute("SELECT notes,revision FROM nova_memory "
                           "WHERE user_id=? AND workspace=?", scope).fetchone()
        return {"workspace": scope[1], "notes": json.loads(row["notes"]) if row else [],
                "revision": row["revision"] if row else 0}
    if method != "PUT":
        raise ApiError(405, "Unsupported memory operation")
    if body.get("workspace") != scope[1]:
        raise ApiError(409, "Workspace changed. Reload before saving.")
    revision, notes = body.get("revision"), body.get("notes")
    if type(revision) is not int or not 0 <= revision < 2147483647:
        raise ApiError(400, "Invalid memory revision")
    if not isinstance(notes, list) or len(notes) > 20:
        raise ApiError(400, "You can save up to 20 memories. Remove one to make room.")
    if any(not isinstance(n, str) or not 1 <= len(n.strip()) <= 300 or "\x00" in n
           for n in notes):
        raise ApiError(400, "Each memory must be 1–300 characters.")
    notes = list(dict.fromkeys(n.strip() for n in notes))
    data = json.dumps(notes)
    if revision:
        changed = conn.execute("UPDATE nova_memory SET notes=?,revision=revision+1 "
                               "WHERE user_id=? AND workspace=? AND revision=?",
                               (data, *scope, revision))
    else:
        changed = conn.execute("INSERT INTO nova_memory(user_id,workspace,notes,revision) "
                               "VALUES(?,?,?,1) ON CONFLICT(user_id,workspace) DO NOTHING",
                               (*scope, data))
    conn.commit()
    if not changed.rowcount:
        raise ApiError(409, "Memory changed. Reopen Memory to see the latest notes.")
    return {"workspace": scope[1], "notes": notes, "revision": revision + 1}


def memory_match(text):
    """(show, save, edit, forget) when the message manages memory, else None."""
    show = re.fullmatch(r"(?:show|list|view) (?:my )?memor(?:y|ies)|what do you remember(?: about me)?\??",
                        text, re.I)
    save = re.fullmatch(r"(?:please +)?(?:remember that |remember[:,] *|save to memory:? |remember (?!when |what |how |me\b))(.+)",
                        text, re.I | re.S) if not text.endswith("?") else None
    edit = re.fullmatch(r"(?:edit|update|change) memory #?(\d{1,3})(?: to |: *)(.+)", text, re.I | re.S)
    forget = re.fullmatch(r"(?:forget|remove|delete) memory #?(\d{1,3})", text, re.I)
    return (show, save, edit, forget) if show or save or edit or forget else None


def memory_label(text):
    """Stands in for a memory message in history, so notes stay out of it."""
    found = memory_match(text)
    return found and next(label for hit, label in zip(found, (
        "Show my memories", "Save a memory", "Manage memory", "Manage memory")) if hit)


# Only the member's message can change memory, never a proposed model action.
def _memory_command(conn, user_id, text, memory, messages):
    found = memory_match(text)
    if not found:
        return None
    show, save, edit, forget = found
    notes = memory["notes"].copy()
    revision = memory["revision"]
    if show:
        return "Show my memories", "Saved memories", True
    if save:
        note = save[1].strip()
        if note in notes:
            return "Save a memory", "That note is already saved.", False
        notes.append(note)
        label, reply = "Save a memory", "Saved for future chats in this workspace."
    else:
        index = int((edit or forget)[1]) - 1
        # Numbers only refer to a list the member just saw in this chat.
        if not messages or messages[-1].get("memory_revision") != revision or not 0 <= index < len(notes):
            return "Manage memory", "Check the current numbers, then ask again.", True
        if edit:
            notes[index] = edit[2].strip()
            label, reply = "Edit a memory", "Memory updated."
        else:
            notes.pop(index)
            label, reply = "Forget a memory", "Memory removed."
    assistant_memory(conn, user_id, "PUT", dict(memory, notes=notes))
    return label, reply + " Say “show my memories” to review them.", False


def _profile_command(conn, text):
    """Resolve model switches locally, without sending key details to a model."""
    from . import drafter
    switch = re.fullmatch(r"(?:switch to|use model|switch model to) (.+)", text, re.I)
    usage = re.fullmatch(r"(?:show |check )?(?:my )?(?:ai |model )?usage[?.]?", text, re.I)
    listing = re.fullmatch(r"(?:show|list) (?:my )?(?:saved )?(?:ai )?models[?.]?", text, re.I)
    if not (switch or usage or listing):
        return None
    owner = models.current_actor()
    state = drafter.profiles_status(conn, owner)
    if usage:
        rows = state["usage"]
        return "\n".join(
            f"{r['provider']} · {r['model']} — {r['requests']} requests, "
            f"{r['tokens']} reported tokens ({r['unreported']} requests without token data)"
            for r in rows) or "No model requests recorded yet."
    profiles = state["profiles"]
    if not profiles and state["configured"]:
        profiles = [dict(state, active=True, id=0)]
    if not profiles:
        return "No saved models. Add your first key in AI settings."
    if switch:
        name = switch[1].strip().lower()
        matches = [p for p in profiles if name in (p["model"].lower(), p["provider"],
                                                   f"profile {p['id']}")]
        if len(matches) == 1:
            selected = matches[0]
            if not selected["active"]:
                drafter.select_profile(conn, owner, selected["id"])
            return f"Now using {selected['provider']} · {selected['model']} for Nova and drafting."
    return "Choose a saved model by saying “switch to profile” followed by its number.\n" + "\n".join(
        f"Profile {p['id']} · {p['provider']} · {p['model']}" + (" (active)" if p["active"] else "")
        for p in profiles)


def assistant_model_error(e: Exception) -> ApiError:
    """The ApiError a member sees for a failed Nova model call."""
    from . import assistant, drafter
    raw = str(e)
    if raw.startswith("Your AI model can't read images."):
        return ApiError(502, raw, "provider")
    return ApiError(502, drafter.friendly_error(e) + " Nothing was changed.", "provider")


def assistant_chat(conn, params, body, *, memory=None):
    """Nova, the workspace assistant: BYOK chat that returns a reply plus
    validated actions. The threads endpoint carries out the actions (nova.py);
    sends, deletions and releasing approved mail wait for the member's approval."""
    from . import assistant, drafter
    msgs = body.get("messages")
    if not isinstance(msgs, list) or not msgs:
        raise ApiError(400, "'messages' must be a non-empty list")
    clean = []
    for msg in msgs[-40:]:
        if not isinstance(msg, dict):
            continue
        role = "user" if msg.get("role") == "user" else "assistant"
        content = str(msg.get("content") or "")[:4000]
        if not content.strip():
            continue
        item = {"role": role, "content": content}
        if msg.get("kind") == assistant.SUMMARY_KIND and role == "assistant":
            item["kind"] = assistant.SUMMARY_KIND     # compaction summary
        if role == "user" and isinstance(msg.get("files"), list):
            names = [re.sub(r"[\x00-\x1f\x7f]", "", str(n)).strip()[:120]
                     for n in msg["files"] if isinstance(n, str)]
            names = [n for n in names if n][:5]
            if names:
                item["files"] = names            # names only, for later history
        clean.append(item)
    if not clean:
        raise ApiError(400, "no message content")
    if not drafter.is_enabled(conn):
        raise ApiError(400, "add your AI key in AI setup to chat with the assistant")
    try:
        if type(body.get("open_campaign_id")) is int:
            clean[-1]["open_campaign_id"] = body["open_campaign_id"]
        if memory:
            return 200, assistant.respond(conn, clean, memory=memory)
        return 200, assistant.respond(conn, clean)
    except drafter.DraftError as e:
        print(f"[nova] model call failed: {type(e.__cause__ or e).__name__}", flush=True)
        raise assistant_model_error(e)


def prospect_search(conn, params, body):
    """Find company candidates on OpenStreetMap by keyword + location. Returns
    candidates for review — nothing is saved here."""
    from . import prospect
    keyword = opt_str(body, "keyword") or ""
    place = opt_str(body, "location") or opt_str(body, "place") or ""
    limit = opt_int(body, "limit", lo=1, hi=100) or 25
    if not place:
        raise ApiError(400, "a location is required (city, region or country)")
    try:
        return 200, prospect.discover(keyword, place, limit)
    except prospect.ProspectError as e:
        msg = str(e)
        upstream = any(s in msg for s in
                       ("reach the map", "invalid data", "too large",
                        "timed out", "map service"))
        raise ApiError(502 if upstream else 400, msg)


def places_search(conn, params, body):
    """Places matching a typed address. `full` = a whole address, not a prefix."""
    from . import prospect
    q = (params.get("q") or "").strip()[:200]
    if len(q) < 3:
        return 200, {"places": []}
    try:
        return 200, prospect.find_places(q, full=params.get("full") == "1")
    except prospect.ProspectError:
        raise ApiError(502, "The address lookup is busy. Try again in a moment, "
                            "or click the map to place the pin.")


def places_company(conn, params, body):
    """Find a company's address: from its own website, then map listings."""
    from . import enrich, prospect
    name = (params.get("name") or "").strip()[:200]
    site = (params.get("site") or "").strip()[:300]
    if site:
        try:
            address = enrich.site_address(site)
            if address:
                found = prospect.find_places(address, full=True)["places"]
                return 200, {"source": "website", "address": address, "places": found[:1]}
        except prospect.ProspectError:      # the address is still worth showing
            return 200, {"source": "website", "address": address, "places": []}
    try:
        places = prospect.find_company(name) if len(name) > 2 else []
    except prospect.ProspectError:
        raise ApiError(502, "The address lookup is busy. Try again in a moment.")
    return 200, {"source": "map", "address": None, "places": places}


def places_reverse(conn, params, body):
    """The address at a spot on the map."""
    from . import prospect
    try:
        pin = opt_pin({k: float(params[k]) for k in ("lat", "lon")})
    except (KeyError, ValueError):
        raise ApiError(400, "that isn't a valid position on the map")
    try:
        return 200, {"place": prospect.place_at(pin["lat"], pin["lon"])}
    except prospect.ProspectError:
        raise ApiError(502, "The address lookup is busy. Try again in a moment.")


def prospect_import(conn, params, body):
    """Save selected OpenStreetMap candidates as companies (owner-scoped,
    deduped by name+domain). Does not create contacts."""
    companies = body.get("companies")
    if not isinstance(companies, list) or not companies:
        raise ApiError(400, "'companies' must be a non-empty list")
    if len(companies) > 500:
        raise ApiError(400, "too many at once (max 500)")
    imported, ids, skipped = 0, [], 0
    for c in companies:
        if not isinstance(c, dict) or not (opt_str(c, "name") or ""):
            skipped += 1
            continue
        cid = models.upsert_company(conn, {
            "name": opt_str(c, "name"),
            "domain": opt_str(c, "domain") or None,
            "industry": opt_str(c, "industry") or None,
            "location": opt_str(c, "location") or None,
            "website": opt_str(c, "website") or None,
            "signals": ["OpenStreetMap"],
            **opt_pin(c),
        })
        ids.append(cid)
        imported += 1
    return 200, {"imported": imported, "ids": ids, "skipped": skipped}


_PLAN_SYSTEM = (
    "You turn a plain description of an ideal customer into ONE OpenStreetMap "
    "business search. Reply ONLY with JSON: {\"keyword\": str, \"location\": "
    "str, \"note\": str}. keyword is a single business type/word people would "
    "map-tag (e.g. 'dentist', 'law firm', 'gym'); location is a city/region/"
    "country; note is one short sentence on your choice. No prose outside JSON."
)
_PICK_SYSTEM = (
    "You help pick which company candidates best match an ideal-customer "
    "description. Reply ONLY with JSON: {\"picks\": [{\"index\": int, "
    "\"reason\": str}]}, where index refers to the numbered candidates and "
    "reason is one short phrase. Include only genuinely good fits, best first. "
    "No prose outside JSON."
)


def prospect_ai_plan(conn, params, body):
    """Turn a free-text ideal-customer description into a keyword + location
    for the OpenStreetMap search, using the member's own AI key. Suggests
    only — the user still runs and reviews the search."""
    from . import drafter
    desc = (opt_str(body, "description") or "").strip()
    if not desc:
        raise ApiError(400, "describe the customers you want to find")
    try:
        out = drafter.complete_json(conn, _PLAN_SYSTEM, f"Ideal customer: {desc}")
    except drafter.DraftError as e:
        raise ApiError(400, str(e))
    if not isinstance(out, dict):
        raise ApiError(400, "the model did not return a usable plan")
    return 200, {"keyword": str(out.get("keyword", "")).strip()[:80],
                 "location": str(out.get("location", "")).strip()[:120],
                 "note": str(out.get("note", "")).strip()[:300]}


def prospect_ai_pick(conn, params, body):
    """Rank/select which candidate companies fit the description, using the
    member's own AI key. Returns picks (index + reason) for the user to review
    before importing — nothing is saved here."""
    from . import drafter
    desc = (opt_str(body, "description") or "").strip()
    cands = body.get("candidates")
    if not desc:
        raise ApiError(400, "describe the customers you want to find")
    if not isinstance(cands, list) or not cands:
        raise ApiError(400, "no candidates to evaluate")
    cands = cands[:60]  # bound tokens
    lines = []
    for i, c in enumerate(cands):
        if not isinstance(c, dict):
            continue
        lines.append(f"{i}. {c.get('name','')} — {c.get('industry','')} — "
                     f"{c.get('location','')} — {c.get('website','') or c.get('domain','')}")
    prompt = f"Ideal customer: {desc}\n\nCandidates:\n" + "\n".join(lines)
    try:
        out = drafter.complete_json(conn, _PICK_SYSTEM, prompt)
    except drafter.DraftError as e:
        raise ApiError(400, str(e))
    raw = out.get("picks") if isinstance(out, dict) else out
    picks = []
    seen = set()
    for p in (raw or []):
        if not isinstance(p, dict):
            continue
        try:
            idx = int(p.get("index"))
        except (TypeError, ValueError):
            continue
        if idx < 0 or idx >= len(cands) or idx in seen:
            continue
        seen.add(idx)
        picks.append({"index": idx, "reason": str(p.get("reason", "")).strip()[:200]})
    return 200, {"picks": picks, "evaluated": len(cands)}


def message_draft(conn, params, body, message_id: int):
    """Suggest a subject/body for a draft with AI, using the acting member's own
    key. Returns the suggestion only — NOT saved and NOT approved. Saving is the
    operator's existing edit, which bumps the revision and clears approval."""
    from . import drafter
    if models.get_message(conn, message_id) is None:
        raise ApiError(404, "message not found")
    try:
        suggestion = drafter.draft_for_message(conn, message_id)
    except drafter.DraftError as e:
        msg = str(e)
        # A key/config problem is the client's to fix (400); a model/network
        # failure is upstream (502). Nothing is ever saved on error.
        client_problem = any(s in msg for s in
                             ("API key", "not found", "not configured", "encryption"))
        raise ApiError(400 if client_problem else 502, msg)
    return 200, {"message_id": message_id, "suggestion": suggestion}


def message_delete(conn, params, body, message_id: int):
    if not models.get_message(conn, message_id):
        raise ApiError(404, "message not found")
    try:
        models.delete_message(conn, message_id)
    except ValueError as e:
        raise ApiError(400, str(e))
    return 200, {"ok": True}


_BULK_ACTIONS = {"reject": models.reject_message, "restore": models.restore_message,
                 "delete": models.delete_message}


def messages_bulk(conn, params, body):
    """Reject, restore or delete many drafts in one request. Each id is checked
    against the acting member's scope and handled independently, so one draft
    that can't be changed never blocks the rest; every failure is reported with
    its reason."""
    action = _BULK_ACTIONS.get(body.get("action"))
    ids = body.get("ids")
    if action is None:
        raise ApiError(400, "'action' must be reject, restore or delete")
    if (not isinstance(ids, list) or not ids or len(ids) > 5000
            or not all(type(i) is int and i > 0 for i in ids)):
        raise ApiError(400, "'ids' must be a list of 1-5000 message ids")
    done, failed = [], []
    for mid in dict.fromkeys(ids):
        if not models.get_message(conn, mid):      # owner-scoped
            failed.append({"id": mid, "reason": "message not found"})
            continue
        try:
            action(conn, mid)
            done.append(mid)
        except ValueError as e:
            failed.append({"id": mid, "reason": str(e)})
    return 200, {"done": done, "failed": failed}


def _message_action(conn, message_id: int, action: str, body: dict):
    msg = models.get_message(conn, message_id)
    if not msg:
        raise ApiError(404, "message not found")
    try:
        if action == "approve":
            # Approval binds to BOTH the reviewed revision and the reviewed
            # recipient, verified atomically against current state; stale
            # reviews get 409 + refresh prompt.
            rev = _expected_revision(body)
            recipient = opt_str(body, "expected_recipient")
            if not recipient:
                raise ApiError(400, "'expected_recipient' is required — "
                                    "reload the review queue and retry")
            models.approve_message(conn, message_id, rev, recipient)
        elif action == "reject":
            models.reject_message(conn, message_id)
        elif action == "restore":
            models.restore_message(conn, message_id)
        elif action == "replied":
            models.mark_replied(conn, message_id)
            models.stop_followups_for_message(conn, message_id)
        elif action == "bounced":
            models.record_bounce(conn, message_id)
        elif action == "schedule":
            # Approval-by-default: scheduling is a downstream step, never a
            # substitute for approval. The data layer refuses unapproved or
            # stale-revision scheduling; an unapproved draft stays visible
            # and actionable in the review queue.
            rev = _expected_revision(body)
            # An explicit 'scheduled_at' is read as local wall-clock in the
            # campaign's zone (resolved to an absolute instant by the data
            # layer, with the DST gap/fold policy). With none supplied the
            # default is an absolute 30 minutes from now (UTC), independent
            # of any zone.
            when = opt_str(body, "scheduled_at")
            if not when:
                when = (datetime.now(timezone.utc)
                        + timedelta(minutes=30)).isoformat(timespec="seconds")
            models.schedule_message(conn, message_id, when, rev)
        else:
            raise ApiError(404, "unknown action")
    except models.StaleReviewError as e:
        raise ApiError(409, str(e))
    except ValueError as e:
        raise ApiError(400, str(e))
    return 200, {"ok": True}


def suppressions_list(conn, params, body):
    return 200, {"suppressions": models.list_suppressions(conn)}


def suppressions_create(conn, params, body):
    email = (opt_str(body, "email") or "").lower()
    domain = (opt_str(body, "domain") or "").lower()
    if not email and not domain:
        raise ApiError(400, "provide 'email' or 'domain'")
    if email and "@" not in email:
        raise ApiError(400, "'email' must contain '@'")
    sid = models.add_suppression(conn, email=email, domain=domain,
                                 reason=opt_str(body, "reason") or "manual",
                                 note=opt_str(body, "note") or "")
    return 200, {"id": sid}


def suppressions_delete(conn, params, body, suppression_id: int):
    if not models.remove_suppression(conn, suppression_id):
        raise ApiError(404, "not on your do-not-email list")
    return 200, {"ok": True}


def meetings_list(conn, params, body):
    return 200, {"meetings": models.list_meetings(conn)}


def meetings_create(conn, params, body):
    title = req_str(body, "title", max_key="campaign_name")
    when = req_str(body, "scheduled_at", max_key="domain")
    try:
        datetime.fromisoformat(when)
    except ValueError:
        raise ApiError(400, "'scheduled_at' must be an ISO datetime")
    contact_id = opt_int(body, "contact_id")
    company_id = opt_int(body, "company_id")
    if not contact_id and not company_id:
        raise ApiError(400, "provide 'contact_id' or 'company_id'")
    status = opt_str(body, "status") or "scheduled"
    if status not in ("scheduled", "completed", "no_show", "canceled"):
        raise ApiError(400, "'status' must be scheduled|completed|no_show|canceled")
    try:
        mid = models.create_meeting(conn, {"title": title, "scheduled_at": when,
                                           "contact_id": contact_id,
                                           "company_id": company_id,
                                           "status": status,
                                           "notes": opt_str(body, "notes")})
    except ValueError:
        raise ApiError(404, "contact or company not found")
    return 200, {"id": mid}


def events_list(conn, params, body):
    return 200, {"events": models.recent_events(conn, limit=100)}


# ---- Sending domains --------------------------------------------------------

def _replies_public(row) -> dict:
    d = dict(row)
    status = (d.get("reply_status") or "off").strip().lower()
    if status not in ("off", "pending", "verified", "failed"):
        status = "off"
    recs = d.get("reply_records")
    try:
        records = json.loads(recs) if recs else []
    except (ValueError, TypeError):
        records = []
    if not isinstance(records, list):
        records = []
    return {
        "status": status,
        "domain": d.get("reply_domain"),
        "records": records,
        "forward_to": d.get("reply_forward_to"),
        "checked_at": d.get("reply_checked_at"),
        "error": d.get("reply_error"),
    }


def _domain_public(row) -> dict:
    """A sending_domains row safe to return: never the encrypted-secret ref,
    provider_records parsed from its stored JSON into a list, and reply
    settings in one nested 'replies' object (raw reply_* columns removed)."""
    d = dict(row)
    d.pop("provider_secret_ref", None)
    recs = d.get("provider_records")
    if recs:
        try:
            d["provider_records"] = json.loads(recs)
        except (ValueError, TypeError):
            d["provider_records"] = []
    d["replies"] = _replies_public(row)
    for key in list(d):
        if key.startswith("reply_"):
            d.pop(key, None)
    return d


def _domain_row(conn, domain_id: int, owner: str):
    return conn.execute(
        "SELECT * FROM sending_domains WHERE id=? AND "
        "(owner_email = ? OR owner_email IS NULL)", (domain_id, owner)).fetchone()


def domains_list(conn, params, body):
    owner = models.current_actor()
    rows = conn.execute(
        "SELECT * FROM sending_domains WHERE owner_email = ? OR owner_email IS NULL "
        "ORDER BY role, domain", (owner,)).fetchall()
    return 200, {"domains": [_domain_public(r) for r in rows]}


def readiness_get(conn, params, body):
    """Read-only live-readiness report. SMTP is 'unchecked' here — the live
    SMTP probe only runs via the explicitly authorized POST below."""
    from . import readiness
    return 200, readiness.report(conn)


def readiness_smtp_check(conn, params, body):
    """Explicitly authorized SMTP readiness probe: connect + log in, NO send.
    Returns a fresh full report with the SMTP check now Ready / Needs setup."""
    from . import readiness, mailer
    return 200, readiness.report(conn, smtp_probe=mailer.verify_connection)


def domain_create(conn, params, body):
    from . import domainhealth
    domain = req_str(body, "domain", max_key="domain")
    ok, reason = domainhealth.validate_domain(domain)
    if not ok:
        raise ApiError(400, reason)
    role = body.get("role") or "sending"
    if role not in ("email", "sending"):
        raise ApiError(400, "role must be 'email' or 'sending'")
    import sqlite3
    try:
        conn.execute(
            "INSERT INTO sending_domains (domain, role, notes, owner_email, dkim_selector) "
            "VALUES (?,?,?,?,?)",
            (domainhealth.normalize_domain(domain), role, opt_str(body, "notes"),
             models.current_actor(), opt_str(body, "dkim_selector")))
        dbmod.safe_commit(conn)
    except sqlite3.IntegrityError:
        raise ApiError(400, "domain already saved")
    return 200, {"ok": True}


def domain_delete(conn, params, body, domain_id: int):
    owner = models.current_actor()
    row = _domain_row(conn, domain_id, owner)
    ref = dict(row).get("provider_secret_ref") if row is not None else None
    conn.execute("DELETE FROM sending_domains WHERE id=? AND "
                 "(owner_email = ? OR owner_email IS NULL)", (domain_id, owner))
    dbmod.safe_commit(conn)
    if ref:                                 # drop the encrypted provider key too
        from . import secrets
        try:
            secrets.delete(conn, ref)
        except Exception:
            pass
    return 200, {"ok": True}


def domain_verify(conn, params, body, domain_id: int):
    """Actually connect a domain: look up its published SPF / DKIM / DMARC / MX
    records in DNS (dnspython if present, else DNS-over-HTTPS — works on hosts
    without dnspython) and mark it verified when SPF + DMARC (and DKIM, when a
    selector is known) are live. Read-only DNS; sends no mail."""
    from . import dns_checks
    owner = models.current_actor()
    row = conn.execute(
        "SELECT * FROM sending_domains WHERE id=? AND "
        "(owner_email = ? OR owner_email IS NULL)", (domain_id, owner)).fetchone()
    if row is None:
        raise ApiError(404, "domain not found")
    d = dict(row)
    override_sel = opt_str(body, "dkim_selector")
    selector = override_sel or d.get("dkim_selector")
    result = dns_checks.verify_domain(d["domain"], dkim_selector=selector)
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    verified_at = now if result.get("connected") else None
    conn.execute(
        "UPDATE sending_domains SET last_checked_at=?, verified_at=?, "
        "dkim_selector=COALESCE(?, dkim_selector) WHERE id=?",
        (now, verified_at, override_sel, domain_id))
    dbmod.safe_commit(conn)
    result["verified_at"] = verified_at
    result["last_checked_at"] = now
    return 200, result


# ---- Connect a domain to an email provider (Resend/Postmark/…) --------------

def providers_catalog(conn, params, body):
    """The provider picker + guided setup content (no secrets). Lets the UI
    show how to connect each provider and which key fields it needs."""
    from . import providers, secrets
    return 200, {"providers": providers.catalog(),
                 "secrets_available": secrets.available()}


def _now_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def domain_provider_connect(conn, params, body, domain_id: int):
    """Register this domain with an email provider using the member's own API
    key. Returns the DNS records the provider needs (to publish at the DNS
    host) and the current verification status. The key is encrypted at rest and
    never returned."""
    from . import providers, secrets
    if not secrets.available():
        raise ApiError(503, "credential encryption is unavailable on the server "
                            "('cryptography' is not installed) — provider "
                            "connect is disabled")
    owner = models.current_actor()
    row = _domain_row(conn, domain_id, owner)
    if row is None:
        raise ApiError(404, "domain not found")
    d = dict(row)
    provider = (body.get("provider") or "").strip().lower()
    cat = providers.CATALOG.get(provider)
    if not cat:
        raise ApiError(400, "unknown provider")
    if not providers.is_api_provider(provider):
        raise ApiError(400, f"{cat['label']} connects through its SMTP relay — "
                            "follow the setup steps and connect it under My "
                            "Mailbox instead.")
    creds = {}
    for name in providers.key_field_names(provider):
        v = (body.get(name) or "").strip()
        if not v:
            raise ApiError(400, f"'{name}' is required for {cat['label']}")
        creds[name] = v
    from_email = opt_str(body, "from_email")
    from_name = opt_str(body, "from_name")
    region = opt_str(body, "region")
    try:
        res = providers.connect_domain(provider, creds, d["domain"], region=region)
    except providers.ProviderError as e:
        raise ApiError(400, str(e))
    ref = d.get("provider_secret_ref") or secrets.new_ref("dom")
    secrets.put(conn, ref, json.dumps(creds))
    conn.execute(
        "UPDATE sending_domains SET provider=?, provider_secret_ref=?, "
        "provider_remote_id=?, provider_status=?, provider_records=?, "
        "provider_region=?, return_path_domain=?, "
        "from_email=COALESCE(?, from_email), from_name=COALESCE(?, from_name), "
        "verified_at=? WHERE id=?",
        (provider, ref, res.get("remote_id"), res.get("status"),
         json.dumps(res.get("records") or []), res.get("region"),
         res.get("return_path_domain"), from_email, from_name,
         _now_stamp() if res.get("status") == "verified" else None, domain_id))
    dbmod.safe_commit(conn)
    try:
        print(f"[provider] connect domain={d.get('domain')} provider={provider} "
              f"remote_id={res.get('remote_id')} status={res.get('status')}",
              flush=True)
    except Exception:
        pass
    models.log_event(conn, "domain_provider_connected",
                     f"{d['domain']} connected via {provider}",
                     entity=f"domain:{domain_id}")
    return 200, {"ok": True, "provider": provider, "status": res.get("status"),
                 "records": res.get("records") or [],
                 "return_path_domain": res.get("return_path_domain")}


def domain_provider_refresh(conn, params, body, domain_id: int):
    """Re-check verification with the provider (it polls DNS on its side) and
    update the stored status + records. Marks the domain verified when the
    provider reports it verified."""
    from . import providers, secrets
    owner = models.current_actor()
    row = _domain_row(conn, domain_id, owner)
    if row is None:
        raise ApiError(404, "domain not found")
    d = dict(row)
    provider = d.get("provider")
    if not provider or not providers.is_api_provider(provider):
        raise ApiError(400, "this domain is not connected to a provider")
    raw = secrets.get(conn, d.get("provider_secret_ref") or "")
    creds = json.loads(raw) if raw else {}
    try:
        res = providers.refresh_domain(provider, creds, d.get("provider_remote_id"))
    except providers.ProviderError as e:
        raise ApiError(400, str(e))
    # Diagnostic (no secrets — DNS record names/statuses are public data): shows
    # exactly what the provider reports so a stuck "pending" can be pinpointed.
    try:
        print(f"[provider] refresh domain={d.get('domain')} provider={provider} "
              f"remote_id={d.get('provider_remote_id')} status={res.get('status')} "
              f"records={[(r.get('label'), r.get('name'), r.get('status')) for r in (res.get('records') or [])]}",
              flush=True)
    except Exception:
        pass
    now = _now_stamp()
    verified_at = now if res.get("status") == "verified" else None
    conn.execute(
        "UPDATE sending_domains SET provider_status=?, provider_records=?, "
        "last_checked_at=?, verified_at=? WHERE id=?",
        (res.get("status"), json.dumps(res.get("records") or []), now,
         verified_at, domain_id))
    dbmod.safe_commit(conn)
    return 200, {"ok": True, "provider": provider, "status": res.get("status"),
                 "records": res.get("records") or [], "verified_at": verified_at,
                 "last_checked_at": now}


def domain_provider_disconnect(conn, params, body, domain_id: int):
    """Forget a domain's provider connection and delete its encrypted key.
    Leaves the saved domain itself in place."""
    from . import secrets
    owner = models.current_actor()
    row = _domain_row(conn, domain_id, owner)
    if row is None:
        raise ApiError(404, "domain not found")
    ref = dict(row).get("provider_secret_ref")
    conn.execute(
        "UPDATE sending_domains SET provider=NULL, provider_secret_ref=NULL, "
        "provider_remote_id=NULL, provider_status=NULL, provider_records=NULL, "
        "provider_region=NULL, return_path_domain=NULL, verified_at=NULL, "
        "reply_domain=NULL, reply_remote_id=NULL, reply_status=NULL, "
        "reply_records=NULL, reply_forward_to=NULL, reply_checked_at=NULL, "
        "reply_error=NULL WHERE id=?", (domain_id,))
    dbmod.safe_commit(conn)
    if ref:
        try:
            secrets.delete(conn, ref)
        except Exception:
            pass
    return 200, {"ok": True}


# ---- Replies: Resend receiving domain + inbox -----------------------------

def _replies_for_domain(conn, domain_id: int, owner: str | None) -> dict:
    row = _domain_row(conn, domain_id, owner) if owner else None
    if row is None:
        raise ApiError(404, "domain not found")
    return _domain_public(row)["replies"]


def domain_replies_enable(conn, params, body, domain_id: int):
    from . import providers, replies
    owner = models.current_actor()
    row = _domain_row(conn, domain_id, owner) if owner else None
    if row is None:
        raise ApiError(404, "domain not found")
    if "forward_to" in body:
        fwd = body.get("forward_to")
        if not isinstance(fwd, str):
            raise ApiError(400, "Enter one valid email address.")
    else:
        fwd = _login_email() or models.current_actor() or ""
    try:
        replies.enable(conn, dict(row), fwd)
    except replies.ReplyError as e:
        raise ApiError(400, str(e))
    except providers.ProviderError as e:
        raise ApiError(400, replies._plain_provider_error(e, "connect"))
    return 200, {"ok": True,
                 "replies": _replies_for_domain(conn, domain_id, owner)}


def domain_replies_refresh(conn, params, body, domain_id: int):
    from . import providers, replies
    owner = models.current_actor()
    row = _domain_row(conn, domain_id, owner) if owner else None
    if row is None:
        raise ApiError(404, "domain not found")
    try:
        replies.refresh(conn, dict(row))
    except replies.ReplyError as e:
        raise ApiError(400, str(e))
    except providers.ProviderError as e:
        raise ApiError(400, replies._plain_provider_error(e, "refresh"))
    return 200, {"ok": True,
                 "replies": _replies_for_domain(conn, domain_id, owner)}


def domain_replies_update(conn, params, body, domain_id: int):
    from . import replies
    owner = models.current_actor()
    row = _domain_row(conn, domain_id, owner) if owner else None
    if row is None:
        raise ApiError(404, "domain not found")
    if "forward_to" not in body or not isinstance(body.get("forward_to"), str):
        raise ApiError(400, "Enter one valid email address.")
    try:
        replies.set_forward(conn, dict(row), body.get("forward_to"))
    except replies.ReplyError as e:
        raise ApiError(400, str(e))
    return 200, {"ok": True,
                 "replies": _replies_for_domain(conn, domain_id, owner)}


def domain_replies_disable(conn, params, body, domain_id: int):
    from . import replies
    owner = models.current_actor()
    row = _domain_row(conn, domain_id, owner) if owner else None
    if row is None:
        raise ApiError(404, "domain not found")
    replies.disable(conn, dict(row))
    return 200, {"ok": True,
                 "replies": _replies_for_domain(conn, domain_id, owner)}


# ---- Replies inbox --------------------------------------------------------

def _reply_owner(conn) -> str:
    who = models.current_actor()
    if not who:
        raise ApiError(401, "authentication required")
    return who


def _unread_replies(conn) -> int:
    s, a = models._scope("r.owner_email")
    row = conn.execute(
        "SELECT COUNT(*) FROM replies r WHERE r.kind='reply' "
        "AND r.read_at IS NULL" + s, a).fetchone()
    return int(row[0] or 0)


def _replies_connected(conn, owner: str) -> bool:
    from . import mailboxes
    try:
        if any(o == owner for o, _ in mailboxes.verified_imap_boxes(conn)):
            return True
    except Exception:
        pass
    row = conn.execute(
        "SELECT 1 FROM sending_domains WHERE "
        "(LOWER(IFNULL(owner_email,''))=LOWER(?) OR owner_email IS NULL) "
        "AND " + models.reply_source_condition() + " LIMIT 1",
        (owner,)).fetchone()
    return row is not None


def _reply_public(row, detail: bool = False) -> dict:
    d = dict(row)
    body = d.get("body") or ""
    preview = " ".join(str(body).split())[:160]
    try:
        attachments = json.loads(d.get("attachments") or "[]")
    except (ValueError, TypeError):
        attachments = []
    if not isinstance(attachments, list):
        attachments = []
    contact_name = " ".join(
        p for p in (d.get("contact_first") or "", d.get("contact_last") or "")
        if p).strip()
    uid = str(d.get("uid") or "")
    source = "resend" if uid.startswith("resend:") else "imap"
    out = {
        "id": int(d["id"]),
        "kind": d.get("kind"),
        "source": source,
        "from_email": d.get("from_email"),
        "from_name": d.get("from_name"),
        "subject": d.get("subject") or "",
        "preview": preview,
        "received_at": d.get("received_at"),
        "read": bool(d.get("read_at")),
        "campaign_id": d.get("campaign_id"),
        "campaign_name": d.get("campaign_name") or "",
        "contact_id": d.get("contact_id"),
        "contact_name": contact_name,
        "attachments": attachments,
        "forwarded": bool(d.get("forwarded_at")),
        "forward_error": d.get("forward_error"),
    }
    if detail:
        out["body"] = d.get("body") or ""
        out["reply_to"] = d.get("reply_to")
    return out


def _reply_limit(params: dict, default: int = 50) -> int:
    raw = params.get("limit")
    if raw in (None, ""):
        return default
    try:
        value = int(str(raw).strip())
    except ValueError:
        raise ApiError(400, "'limit' must be a whole number from 1 to 500")
    if value < 1 or value > 500:
        raise ApiError(400, "'limit' must be a whole number from 1 to 500")
    return value


def replies_list(conn, params, body):
    owner = _reply_owner(conn)
    limit = _reply_limit(params)
    before = _id_param(params, "before")
    s, a = models._scope("r.owner_email")
    sql = ("SELECT r.*, cp.name AS campaign_name, "
           "ct.first_name AS contact_first, ct.last_name AS contact_last "
           "FROM replies r LEFT JOIN campaigns cp ON cp.id=r.campaign_id "
           "LEFT JOIN contacts ct ON ct.id=r.contact_id WHERE 1=1" + s)
    args: list = list(a)
    if before is not None:
        sql += " AND r.id < ?"
        args.append(before)
    sql += " ORDER BY r.id DESC LIMIT ?"
    args.append(limit + 1)
    rows = conn.execute(sql, args).fetchall()
    has_more = len(rows) > limit
    rows = rows[:limit]
    return 200, {
        "replies": [_reply_public(r) for r in rows],
        "unread": _unread_replies(conn),
        "has_more": has_more,
        "connected": _replies_connected(conn, owner),
    }


def reply_get(conn, params, body, reply_id: int):
    _reply_owner(conn)
    s, a = models._scope("r.owner_email")
    row = conn.execute(
        "SELECT r.*, cp.name AS campaign_name, "
        "ct.first_name AS contact_first, ct.last_name AS contact_last "
        "FROM replies r LEFT JOIN campaigns cp ON cp.id=r.campaign_id "
        "LEFT JOIN contacts ct ON ct.id=r.contact_id WHERE r.id=?" + s,
        [reply_id, *a]).fetchone()
    if row is None:
        raise ApiError(404, "reply not found")
    return 200, {"reply": _reply_public(row, detail=True)}


def reply_read(conn, params, body, reply_id: int):
    _reply_owner(conn)
    if "read" not in body or not isinstance(body.get("read"), bool):
        raise ApiError(400, "'read' must be true or false")
    s, a = models._scope("owner_email")
    if body.get("read"):
        cur = conn.execute(
            "UPDATE replies SET read_at=COALESCE(read_at, ?) "
            "WHERE id=?" + s, [datetime.now(timezone.utc).isoformat(), reply_id, *a])
    else:
        cur = conn.execute(
            "UPDATE replies SET read_at=NULL WHERE id=?" + s,
            [reply_id, *a])
    if cur.rowcount == 0:
        raise ApiError(404, "reply not found")
    dbmod.safe_commit(conn)
    return 200, {"ok": True, "unread": _unread_replies(conn)}


def replies_read_all(conn, params, body):
    _reply_owner(conn)
    s, a = models._scope("owner_email")
    conn.execute(
        "UPDATE replies SET read_at=? WHERE read_at IS NULL" + s,
        [datetime.now(timezone.utc).isoformat(), *a])
    dbmod.safe_commit(conn)
    return 200, {"ok": True, "unread": _unread_replies(conn)}


def reply_delete(conn, params, body, reply_id: int):
    _reply_owner(conn)
    s, a = models._scope("owner_email")
    cur = conn.execute("DELETE FROM replies WHERE id=?" + s, [reply_id, *a])
    if cur.rowcount == 0:
        raise ApiError(404, "reply not found")
    dbmod.safe_commit(conn)
    return 200, {"ok": True, "unread": _unread_replies(conn)}


def replies_check(conn, params, body):
    from . import replies
    owner = _reply_owner(conn)
    try:
        summary, failed = replies.check_owner(conn, owner, max_age=0)
    except Exception as e:
        try:
            models.log_event(
                conn, "reply_check_error", "manual reply check failed",
                entity="replies", meta={"error": str(e)[:300]})
        except Exception:
            pass
        return 200, {"ok": False, "new": 0,
                     "error": "Outreach couldn’t check for replies. "
                              "It will try again shortly."}
    try:
        replies.forward_pending(conn, owner=owner)
    except Exception as e:
        try:
            models.log_event(
                conn, "reply_forward_error", "reply forward pass failed",
                entity="replies", meta={"error": str(e)[:300]})
        except Exception:
            pass
    error = summary.get("error")
    if not error and failed:
        error = "Outreach couldn’t check for replies. It will try again shortly."
    ok = not failed and not error
    return 200, {"ok": ok, "new": int(summary.get("new", 0) or 0),
                 "error": error}


def domain_records(conn, params, body):
    """Guidance templates for SPF/DKIM/DMARC, plus LIVE published-record status
    (SPF/DMARC/MX) when dnspython is available."""
    from . import domainhealth, dns_checks
    try:
        result = domainhealth.build_records(
            params.get("domain", ""), rua=params.get("rua") or None,
            provider=params.get("provider") or None)
    except ValueError as e:
        raise ApiError(400, str(e))
    if dns_checks.available():
        try:
            result["live"] = dns_checks.domain_health(result["domain"])
            result["notice"] = ("Live DNS checked below. Templates are "
                                 "guidance; confirm published records with "
                                 "your DNS host before tightening policy.")
        except Exception:
            pass  # a lookup failure must never break the templates
    return 200, result


# ---- CSV -------------------------------------------------------------------

MAX_CSV_BODY = 2 * 1024 * 1024  # 2 MiB cap on uploaded CSV text


def import_csv(conn, params, body, kind: str):
    text = body.get("csv")
    if not isinstance(text, str):
        raise ApiError(400, "'csv' text is required")
    if len(text.encode("utf-8")) > MAX_CSV_BODY:
        raise ApiError(413, f"CSV larger than {MAX_CSV_BODY // 1024 // 1024} MiB")
    result = (csv_io.import_contacts(conn, text) if kind == "contacts"
              else csv_io.import_companies(conn, text))
    models.log_event(conn, f"csv_import_{kind}",
                     f"created {result['created']}, updated {result['updated']}, "
                     f"skipped {len(result['skipped'])}")
    return 200, result


def export_csv(conn, params, kind: str):
    text = (csv_io.export_contacts(conn) if kind == "contacts"
            else csv_io.export_companies(conn))
    return 200, {"filename": f"{kind}.csv", "csv": text,
                 "note": "Export cells are sanitized against spreadsheet "
                         "formula injection (leading =+-@ escaped with ')."}


# ---- My Mailbox: per-member sending identities ----------------------------

def _owner(conn) -> str:
    """The acting member's email (set by the session gate). Mailboxes are
    scoped to this so no member sees another's."""
    who = models.current_actor()
    if not who:
        raise ApiError(401, "authentication required")
    return who


def senders_list(conn, params, body):
    """Ready-to-use From addresses for this member: verified mailboxes + the
    default address on each connected/verified sending domain, plus the domains
    themselves (so the UI can warn when a campaign's From isn't on one). Shared
    with Nova via assistant._sending_identities."""
    from . import assistant
    senders, domains = assistant._sending_identities(conn)
    return 200, {"senders": senders, "domains": domains}


def mailboxes_list(conn, params, body):
    from . import mailboxes
    return 200, {"mailboxes": mailboxes.list_for(conn, _owner(conn))}


def mailbox_create(conn, params, body):
    from . import mailboxes, secrets
    if not secrets.available():
        raise ApiError(503, "credential encryption is unavailable on the "
                            "server (the 'cryptography' package is not "
                            "installed) — mailbox connect is disabled")
    try:
        mb = mailboxes.create(conn, _owner(conn), body)
    except mailboxes.MailboxError as e:
        raise ApiError(400, str(e))
    except secrets.SecretStoreError as e:
        raise ApiError(500, str(e))
    return 200, {"mailbox": mb}


def mailbox_get(conn, params, body, mailbox_id: int):
    from . import mailboxes
    mb = mailboxes.get(conn, _owner(conn), mailbox_id)
    if mb is None:
        raise ApiError(404, "mailbox not found")
    return 200, {"mailbox": mb}


def mailbox_update(conn, params, body, mailbox_id: int):
    from . import mailboxes
    try:
        mb = mailboxes.update_credentials(conn, _owner(conn), mailbox_id, body)
    except mailboxes.MailboxError as e:
        raise ApiError(400, str(e))
    return 200, {"mailbox": mb}


def mailbox_delete(conn, params, body, mailbox_id: int):
    from . import mailboxes
    if not mailboxes.delete(conn, _owner(conn), mailbox_id):
        raise ApiError(404, "mailbox not found")
    return 200, {"ok": True}


def mailbox_verify_smtp(conn, params, body, mailbox_id: int):
    from . import mailboxes, mailer
    try:
        mb = mailboxes.verify_smtp(conn, _owner(conn), mailbox_id)
    except mailboxes.MailboxError as e:
        raise ApiError(400, str(e))
    except mailer.MailerError as e:
        raise ApiError(502, str(e))
    return 200, {"mailbox": mb, "check": "smtp", "status": "ok"}


def mailbox_verify_imap(conn, params, body, mailbox_id: int):
    from . import mailboxes, inbox
    try:
        mb = mailboxes.verify_imap(conn, _owner(conn), mailbox_id)
    except mailboxes.MailboxError as e:
        raise ApiError(400, str(e))
    except inbox.InboxError as e:
        raise ApiError(502, str(e))
    return 200, {"mailbox": mb, "check": "imap", "status": "ok"}


def mailbox_poll(conn, params, body, mailbox_id: int):
    """Read this member's mailbox once and process replies/bounces."""
    from . import mailboxes, inbox
    try:
        summary = mailboxes.poll(conn, _owner(conn), mailbox_id)
    except mailboxes.MailboxError as e:
        raise ApiError(400, str(e))
    except inbox.InboxError as e:
        raise ApiError(502, str(e))
    return 200, {"summary": {k: summary[k] for k in
                             ("seen", "replies", "bounces", "review",
                              "duplicates", "errors") if k in summary}}


def mailbox_send_test(conn, params, body, mailbox_id: int):
    """Send one real test email after an EXPLICIT confirmation of the exact
    sender and recipient. `confirm_from` must equal the mailbox's From address
    and `to` is the recipient the member controls. Campaign/live sending is
    untouched — this is a single deliberate authorized send."""
    from . import mailboxes, mailer
    owner = _owner(conn)
    mb = mailboxes.get(conn, owner, mailbox_id)
    if mb is None:
        raise ApiError(404, "mailbox not found")
    to_email = req_str(body, "to", max_key="email")
    confirm_from = (body.get("confirm_from") or "").strip()
    if confirm_from.lower() != (mb["from_email"] or "").strip().lower():
        raise ApiError(400, "confirm_from must match this mailbox's From "
                            "address exactly to authorize the send")
    subject = (body.get("subject") or "").strip()
    text = body.get("body")
    try:
        result = mailboxes.send_test(conn, owner, mailbox_id, to_email,
                                     subject, text if isinstance(text, str) else "")
    except mailboxes.MailboxError as e:
        raise ApiError(400, str(e))
    except mailer.MailerError as e:
        raise ApiError(502, str(e))
    return 200, result
