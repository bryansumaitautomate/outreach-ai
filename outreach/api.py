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
from datetime import datetime, timedelta, timezone

from . import config, csv_io, db as dbmod, models, timezones


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


# ---- validation helpers ---------------------------------------------------

LIMITS = {
    "nova_text": 4000,
    "name": 200, "first_name": 100, "last_name": 100, "title": 200,
    "email": 254, "phone": 60, "linkedin": 300, "location": 200,
    "domain": 253, "industry": 100, "size": 50, "website": 300,
    "notes": 5000, "subject": 500, "body": 20000, "reason": 60, "note": 500,
    "campaign_name": 200, "from_name": 120, "from_email": 254,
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
    })
    models.log_event(conn, "company_added", name, entity=f"company:{cid}")
    return 200, {"id": cid}


def company_update(conn, params, body, company_id: int):
    existing = models.get_company(conn, company_id)
    if not existing:
        raise ApiError(404, "company not found")
    # Merge the patch over the CURRENT row first: a partial update must
    # change only what was sent (upserting by name+domain alone could
    # duplicate the row or null out unmentioned fields).
    merged = {k: existing.get(k) for k in
              ("name", "domain", "industry", "size", "location", "website",
               "signals", "notes")}
    for k in ("domain", "industry", "size", "location", "website", "notes"):
        if k in body:
            merged[k] = opt_str(body, k)
    if "name" in body:
        merged["name"] = req_str(body, "name", max_key="campaign_name")
    if "signals" in body:
        merged["signals"] = body.get("signals") or []
    models.upsert_company(conn, {"id": company_id, **merged})
    return 200, {"ok": True}


def company_delete(conn, params, body, company_id: int):
    models.delete_company(conn, company_id)
    return 200, {"ok": True}


def contacts_list(conn, params, body):
    cid = params.get("company_id")
    lid = params.get("list_id")
    return 200, {"contacts": models.list_contacts(
        conn, q=params.get("q", ""),
        company_id=int(cid) if cid else None,
        email_status=params.get("email_status", ""),
        list_id=int(lid) if lid else None)}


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


def contact_create(conn, params, body):
    from . import verify
    first = req_str(body, "first_name")
    email = opt_str(body, "email")
    if email:
        if verify.classify(email).status == "invalid":
            raise ApiError(400, "email address is not syntactically valid")
    cid = models.upsert_contact(conn, {
        "company_id": opt_int(body, "company_id"),
        "first_name": first,
        "last_name": opt_str(body, "last_name"),
        "title": opt_str(body, "title"),
        "email": email,
        "phone": opt_str(body, "phone"),
        "linkedin": opt_str(body, "linkedin"),
        "location": opt_str(body, "location"),
    })
    return 200, {"id": cid}


def contact_update(conn, params, body, contact_id: int):
    from . import verify
    existing = models.get_contact(conn, contact_id)
    if not existing:
        raise ApiError(404, "contact not found")
    data = {k: opt_str(body, k) for k in
            ["last_name", "title", "phone", "linkedin", "location"] if k in body}
    if "first_name" in body:
        data["first_name"] = req_str(body, "first_name")
    if "email" in body:
        email = opt_str(body, "email")
        if email and verify.classify(email).status == "invalid":
            raise ApiError(400, "email address is not syntactically valid")
        data["email"] = email
    if "company_id" in body:
        data["company_id"] = opt_int(body, "company_id")
    merged = {**existing, **data}
    models.upsert_contact(conn, merged)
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
    return 200, {"campaigns": models.list_campaigns(conn)}


def campaign_get(conn, params, body, campaign_id: int):
    c = models.get_campaign(conn, campaign_id)
    if not c:
        raise ApiError(404, "campaign not found")
    c["sender_warning"] = models.sender_domain_warning(conn, c.get("from_email"))
    return 200, c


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
    try:
        result = models.generate_messages(conn, campaign_id,
                                          contact_ids=ids, step_number=step)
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
                                           step_number=step, use_ai=use_ai)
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


def campaign_approve_send(conn, params, body, campaign_id: int):
    """One-click batch: approve exactly the reviewed items (each bound to the
    revision + recipient the reviewer saw) and then dispatch.

    * Any item whose content revision or recipient changed since the review
      screen loaded is HELD (not approved) and reported under held_review —
      the rest of the batch still proceeds. This preserves the permanent
      approval invariant.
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

    approved, held_review = [], []
    for it in items:
        if not isinstance(it, dict):
            raise ApiError(400, "each item must be an object")
        mid = opt_int(it, "id", lo=1, hi=10 ** 12)
        rev = opt_int(it, "expected_revision", lo=1, hi=10 ** 9)
        rcpt = opt_str(it, "expected_recipient")
        if mid is None or rev is None or not rcpt:
            raise ApiError(400, "each item needs id, expected_revision, "
                                "expected_recipient")
        try:
            models.approve_message(conn, mid, rev, rcpt)
            approved.append(mid)
        except models.StaleReviewError as e:
            held_review.append({"id": mid, "reason": "changed", "detail": str(e)})
        except ValueError as e:
            held_review.append({"id": mid, "reason": "ineligible", "detail": str(e)})

    send_fn = None
    via = None
    if live:
        send_fn, via = _resolve_live_send_fn(conn, campaign.get("from_email"))
    try:
        result = models.run_send_simulation(conn, campaign_id, send_fn=send_fn)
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
    try:
        result = models.run_send_simulation(conn, campaign_id, send_fn=send_fn)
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
    return 200, {"messages": models.list_messages(
        conn, status=params.get("status", ""),
        campaign_id=_id_param(params, "campaign_id"))}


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


def _resolve_list(conn, a):
    """Find the target list by id, else by name. Resolving by name lets an
    add_to_list land on a list created earlier in the same turn (whose id wasn't
    in the snapshot). Returns the list row or None."""
    lid = a.get("list_id")
    if isinstance(lid, int):
        found = models.get_contact_list(conn, lid)
        if found:
            return found
    name = (a.get("list_name") or "").strip().lower()
    if name:
        matches = [l for l in models.list_contact_lists(conn)
                   if (l.get("name") or "").strip().lower() == name]
        if matches:
            return max(matches, key=lambda l: l["id"])   # newest with that name
    return None


def _resolve_campaign(conn, a):
    """Find the target campaign by id, else by name (newest match) — so an action
    can target a campaign created earlier in the same turn. Returns row or None."""
    cid = a.get("campaign_id")
    if isinstance(cid, int):
        found = models.get_campaign(conn, cid)
        if found:
            return found
    name = (a.get("campaign_name") or "").strip().lower()
    if name:
        matches = [c for c in models.list_campaigns(conn)
                   if (c.get("name") or "").strip().lower() == name]
        if matches:
            return max(matches, key=lambda c: c["id"])
    return None


def _nova_edit(conn, a, camp):
    """edit_step / edit_draft for Nova, through the same checks as the editor."""
    cid, cname, changes = camp["id"], camp.get("name") or "", a["changes"]
    if a["type"] == "edit_step":
        number = a["step_number"]
        old = next((s for s in models.get_campaign(conn, cid)["steps"]
                    if s["step_number"] == number), None)
        if not old:
            return f"“{cname}” has no step {number}. Nothing changed."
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
        return f"There is no unsent draft for that contact in “{cname}”. Nothing changed."
    if len(rows) > 1:
        return "That contact has several unsent drafts. Which step should I edit?"
    m = rows[0]
    message_update(conn, {}, {"subject": changes.get("subject", m["subject"]),
                              "body": changes.get("body", m["body"]),
                              "expected_revision": m["revision"]}, m["id"])
    return f"Updated the draft to {m.get('email') or 'that contact'}. It needs your approval before it sends."


def _nova_edit_contact(conn, a):
    fields = dict(a["fields"])
    contact = models.get_contact(conn, a["contact_id"])
    if not contact:
        return "I couldn't find that contact. Nothing changed."
    email = fields.get("email", "").lower()
    if email and any((c.get("email") or "").lower() == email and c["id"] != contact["id"]
                     for c in models.list_contacts(conn, limit=100000)):
        return f"Another contact already uses {email}. Nothing changed."
    company = fields.pop("company_name", None)
    if company:
        match = next((c for c in models.list_companies(conn)
                      if (c.get("name") or "").strip().lower() == company.lower()), None)
        fields["company_id"] = match["id"] if match else models.upsert_company(
            conn, {"name": company})
    contact_update(conn, {}, fields, contact["id"])
    return (f"Updated {a.get('contact_name') or 'the contact'}. "
            "Existing drafts keep their current wording.")


def _draft_note(conn, cid, cname, lst, r, made_step, refreshed):
    """Say exactly who was drafted for, and why anyone was left out."""
    made = r.get("drafted", 0)
    scope = f" using the list “{lst['name']}”" if lst else " from all contacts"
    lead = "Created a starter step 1 (edit it anytime). " if made_step else ""
    if not made and not r["items"]:
        text = (f"{'Created a starter step 1, but ' if made_step else ''}no drafts for "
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
                        ("no_email", "missing an email address")):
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
    """Carry out ONE Nova action server-side, in the acting member's scope, and
    return a short human note of what happened. Covers both the plain writes and
    (once the user has confirmed them) the destructive / outbound actions."""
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
        list_create(conn, {}, {"name": a["name"]})
        return f"Created the list \u201c{a['name']}\u201d."
    if t == "rename_list":
        models.rename_contact_list(conn, a["list_id"], a["name"])
        return f"Renamed the list to \u201c{a['name']}\u201d."
    if t == "delete_list":
        models.delete_contact_list(conn, a["list_id"])
        return f"Deleted the list \u201c{a['list_name']}\u201d."
    if t == "add_to_list":
        lst = _resolve_list(conn, a)
        if not lst:
            return (f"I couldn't find a list called \u201c{a.get('list_name') or ''}\u201d "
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
            return (f"No contacts matched, so \u201c{name}\u201d is unchanged "
                    f"(it has {total}).")
        return (f"Those contacts were already on \u201c{name}\u201d \u2014 "
                f"it still has {total}.")
    if t == "remove_from_list":
        models.remove_contact_from_list(conn, a["list_id"], a["contact_id"])
        return f"Removed that contact from \u201c{a['list_name']}\u201d."
    if t == "create_contact":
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
        campaign_create(conn, {}, {"name": a["name"], "timezone": client_tz})
        return f"Created the campaign \u201c{a['name']}\u201d."
    if t == "rename_campaign":
        campaign_update(conn, {}, {"name": a["name"]}, a["campaign_id"])
        return f"Renamed the campaign to \u201c{a['name']}\u201d."
    if t in ("delete_campaign", "create_first_step", "add_followup", "configure_campaign",
             "edit_step", "edit_draft", "generate_drafts", "show_drafts", "set_campaign_from", "set_campaign_status", "approve_and_send"):
        camp = _resolve_campaign(conn, a)
        if not camp:
            return (f"I couldn't find a campaign called "
                    f"\u201c{a.get('campaign_name') or ''}\u201d \u2014 nothing changed.")
        cid, cname = camp["id"], camp.get("name") or a.get("campaign_name") or ""
    if t == "delete_campaign":
        models.delete_campaign(conn, cid)
        return f"Deleted the campaign \u201c{cname}\u201d."
    if t == "show_drafts":
        start = (a["page"] - 1) * 3
        rows = conn.execute(
            "SELECT ct.email,m.subject,m.body FROM messages m JOIN contacts ct ON ct.id=m.contact_id "
            "WHERE m.campaign_id=? AND m.status='pending_approval' ORDER BY m.id LIMIT 4 OFFSET ?",
            (cid, start)).fetchall()
        if not rows:
            return f"No pending drafts on page {a['page']} for “{cname}”."
        lines = [f"“{cname}” · From {camp.get('from_email') or 'not set'} · pending approval"]
        lines.extend(f"To {r['email']}\n{r['subject']}\n{r['body']}" for r in rows[:3])
        if len(rows) > 3:
            lines.append(f"Ask for draft page {a['page'] + 1} to see more.")
        return "\n\n".join(lines)
    if t in ("edit_step", "edit_draft"):
        return _nova_edit(conn, a, camp)
    if t == "configure_campaign":
        campaign_update(conn, {}, a["settings"], cid)
        summary = ", ".join(f"{k.replace('_', ' ')} {v}" for k, v in a["settings"].items())
        return f"Updated “{cname}” ({summary})."
    if t in ("create_first_step", "add_followup"):
        number = a.get("step_number", 1)
        count = len(models.get_campaign(conn, cid)["steps"])
        if number <= count:
            return f"Step {number} already exists for “{cname}”. I left it unchanged."
        if number != count + 1:
            return f"Create step {count + 1} first for “{cname}”."
        _validate_steps([a])
        # Append only. A concurrent edit must never replace an existing step.
        inserted = conn.execute(
            "INSERT INTO sequence_steps (campaign_id,step_number,subject,body,wait_days) "
            "VALUES (?,?,?,?,?) ON CONFLICT(campaign_id,step_number) DO NOTHING",
            (cid, number, a["subject"], a["body"], a.get("wait_days", 0)))
        dbmod.safe_commit(conn)
        if not inserted.rowcount:
            return f"Step {number} was already added to “{cname}”."
        models.reopen_if_unfinished(conn, cid)
        return f"Created step {number} for “{cname}” with subject “{a['subject']}”."
    if t == "generate_drafts":
        lst = None
        if a.get("list_id") or a.get("list_name"):
            lst = _resolve_list(conn, a)
            if not lst:     # never widen a missing list to every contact
                return (f"I couldn't find the list “{a.get('list_name') or ''}”, "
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
        _, r = campaign_review(conn, {}, {"list_id": lst["id"] if lst else None}, cid)
        return _draft_note(conn, cid, cname, lst, r, made_step, refreshed)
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
    if t == "approve_and_send":
        # Approve every pending draft at its current revision/recipient, then send
        # live. The user confirmed this action, which stands in for per-item review.
        msgs = models.list_messages(conn, campaign_id=cid, limit=100000)
        items = [{"id": m["id"], "expected_revision": m["revision"],
                  "expected_recipient": (m.get("email") or "").strip().lower()}
                 for m in msgs if m["status"] == "pending_approval"]
        if not items:
            return (f"\u201c{cname}\u201d has no pending drafts to send "
                    f"\u2014 draft some first.")
        _, r = campaign_approve_send(conn, {}, {"live": True, "items": items}, cid)
        held = len(r.get("held_review") or [])
        return (f"Approved and sent {r.get('sent', 0)} email"
                f"{'s' if r.get('sent', 0) != 1 else ''} for "
                f"\u201c{cname}\u201d."
                + (f" {held} were held (changed since drafting)." if held else ""))
    if t == "suppress_address":
        suppressions_create(conn, {}, {"email": a["email"], "reason": "nova"})
        return f"{a['email']} is now suppressed \u2014 it will never be emailed."
    return None


def _execute_nova_actions(conn, actions, client_tz=None):
    """Run Nova's actions. Confirmation is CONVERSATIONAL: the model asks the user
    in chat before any destructive/outbound action and only includes the action
    once the user has agreed — so by the time an action reaches here it is meant
    to run. One action can be bulk (e.g. add every contact, send a whole
    campaign), so a single "yes" covers thousands without per-item clicks.

    All actions execute immediately except navigation (assistant.NAV_TYPES), which
    is a UI concern and handed back as a link. Returns (notes, nav_actions)."""
    from . import assistant
    notes, nav = [], []
    for a in actions:
        if a.get("type") in assistant.NAV_TYPES:
            nav.append(a)
            continue
        try:
            note = _run_nova_action(conn, a, client_tz)
            if note:
                notes.append(note)
        except ApiError as e:
            notes.append(f"Couldn't complete that step: {e.message}")
        except Exception as e:  # keep one bad action from sinking the whole turn
            notes.append(f"Couldn't complete that step: {e}")
    return notes, nav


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


# Only the member's message can change memory, never a proposed model action.
def _memory_command(conn, user_id, text, memory, messages):
    notes = memory["notes"].copy()
    revision = memory["revision"]
    show = re.fullmatch(r"(?:show|list|view) (?:my )?memor(?:y|ies)|what do you remember(?: about me)?\??",
                        text, re.I)
    save = re.fullmatch(r"(?:please +)?(?:remember that |remember[:,] *|save to memory:? |remember (?!when |what |how |me\b))(.+)",
                        text, re.I | re.S) if not text.endswith("?") else None
    edit = re.fullmatch(r"(?:edit|update|change) memory #?(\d{1,3})(?: to |: *)(.+)", text, re.I | re.S)
    forget = re.fullmatch(r"(?:forget|remove|delete) memory #?(\d{1,3})", text, re.I)
    if not (show or save or edit or forget):
        return None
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


def assistant_threads(conn, user_id, method, thread_id, body):
    """Keep Nova conversations private even between members of one workspace."""
    from time import monotonic

    scope = (user_id, models.current_actor())
    where = " WHERE user_id=? AND workspace=? AND id=?"
    key = (*scope, thread_id)
    if method == "GET" and thread_id is None:
        rows = conn.execute(
            "SELECT id,title,updated FROM nova_threads WHERE user_id=? AND workspace=? "
            "ORDER BY updated DESC,id DESC", scope)
        return {"threads": [dict(row) for row in rows.fetchall()]}

    messages = []
    if thread_id is not None:
        row = conn.execute("SELECT title,messages FROM nova_threads" + where, key).fetchone()
        if not row:
            raise ApiError(404, "Chat not found")
        title = row["title"]
        messages = json.loads(row["messages"])
        if method == "GET":
            return {"id": thread_id, "title": title, "messages": messages}
        if method == "DELETE":
            conn.execute("DELETE FROM nova_threads" + where, key)
            conn.commit()
            return {"ok": True}
        if method == "PUT":
            title = req_str(body, "title")
            conn.execute("UPDATE nova_threads SET title=?" + where, (title, *key))
            conn.commit()
            return {"title": title}
        if body.get("length") != len(messages):
            raise ApiError(409, "Chat changed in another tab. Reopen it to continue.")
    if method != "POST":
        raise ApiError(405, "Unsupported chat operation")
    if body.get("workspace") != scope[1]:
        raise ApiError(409, "Workspace changed. Reload before continuing.")

    text = req_str(body, "text", max_key="nova_text")
    memory = assistant_memory(conn, user_id, "GET", {})
    command = _memory_command(conn, user_id, text, memory, messages)
    profile_reply = _profile_command(conn, text) if not command else None
    if command:
        text, reply, show_memory = command  # Keep note contents out of history and summaries.
    if not thread_id:
        title = " ".join(text.split())[:72]
    messages.append({"role": "user", "content": text})
    start = monotonic()
    if command:
        result = {"reply": reply}
    elif profile_reply:
        result = {"reply": profile_reply}
    else:
        _, result = assistant_chat(conn, {}, {
            "messages": messages, "open_campaign_id": body.get("open_campaign_id")},
            memory=memory["notes"])
    # Nova carries out its actions itself (it asks in chat before anything
    # destructive/outbound). Only navigation comes back as a UI link.
    client_tz = opt_str(body, "client_timezone")
    if client_tz and not timezones.is_valid_zone(client_tz):
        client_tz = None
    notes, nav_actions = _execute_nova_actions(conn, result.get("actions") or [], client_tz)
    if result.get("setup_note"):
        notes.append(result["setup_note"])
    if result.get("dropped"):
        # Some step the model planned didn't validate (bad/invented id). Say so,
        # so Nova's own wording can't claim an action that never happened.
        notes.append("I couldn't carry out one of the steps I planned because "
                     "its details were missing or invalid.")
    # The model wrote its prose before execution. Only server results can
    # describe writes, including partial success in a multi-action turn.
    reply = result.get("reply") or "…"
    if notes:
        # Server results replace the model's prose, but a question it asked the
        # user (e.g. a confirmation) must not vanish with it.
        question = re.search(r"[^.!?\n]+\?\s*$", reply)
        if question and not result.get("setup_note") and not result.get("dropped"):
            notes.append(question[0].strip())
        reply = notes[0] if len(notes) == 1 else "\n".join("• " + n for n in notes)
    messages.append({"role": "assistant", "content": reply,
                     "intent": None if notes else result.get("intent"),
                     "steps": [] if notes else result.get("steps") or [],
                     "actions": nav_actions,
                     "secs": max(1, round(monotonic() - start))})
    if command and show_memory:
        messages[-1]["memory_revision"] = memory["revision"]
    if any(a["type"] in ("create_first_step", "add_followup", "configure_campaign", "generate_drafts", "set_campaign_from",
                         "create_campaign", "edit_step", "edit_draft", "edit_contact",
                         "set_campaign_status")
           for a in result.get("actions", [])):
        messages[-1]["campaign_changed"] = True
    # Long chat? Fold the older turns into a summary so the conversation can
    # go on indefinitely without Nova losing the thread.
    from . import assistant as _assistant
    messages = _assistant.compact(conn, messages)

    data = json.dumps(messages)
    updated = datetime.now(timezone.utc).isoformat()
    if thread_id is None:
        thread_id = conn.execute(
            "INSERT INTO nova_threads(user_id,workspace,title,messages,updated) VALUES(?,?,?,?,?)",
            (*scope, title, data, updated)).lastrowid
    else:
        changed = conn.execute("UPDATE nova_threads SET messages=?,updated=?" + where +
                               " AND messages=?", (data, updated, *key, row["messages"]))
        conn.commit()
        if not changed.rowcount:
            raise ApiError(409, "Chat changed. Reopen it to continue.")
    conn.commit()
    if command and show_memory:
        # Display the list for this response only, never persist it in a thread.
        lines = [f"{i}. {n}" for i, n in enumerate(memory["notes"], 1)]
        messages[-1]["content"] += ("\n" + "\n".join(lines) +
            "\nSay “edit memory 1 to …” or “forget memory 1”." if lines else
            "\nNothing saved yet. Say “Remember that …” to add a note.")
    return {"id": thread_id, "title": title, "messages": messages}


def assistant_chat(conn, params, body, *, memory=None):
    """Nova, the workspace assistant: BYOK chat that returns a reply plus
    validated actions. The threads endpoint carries out the write actions itself
    (api._execute_nova_actions) — no confirm step. Live sending still goes through
    the human review gate, so the assistant can draft but never send or approve."""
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
        raise ApiError(502, str(e))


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

def _domain_public(row) -> dict:
    """A sending_domains row safe to return: never the encrypted-secret ref,
    and provider_records parsed from its stored JSON into a list."""
    d = dict(row)
    d.pop("provider_secret_ref", None)
    recs = d.get("provider_records")
    if recs:
        try:
            d["provider_records"] = json.loads(recs)
        except (ValueError, TypeError):
            d["provider_records"] = []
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
        "provider_region=NULL, return_path_domain=NULL, verified_at=NULL "
        "WHERE id=?", (domain_id,))
    dbmod.safe_commit(conn)
    if ref:
        try:
            secrets.delete(conn, ref)
        except Exception:
            pass
    return 200, {"ok": True}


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
