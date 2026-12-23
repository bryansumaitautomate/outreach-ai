"""Conversational workspace assistant ("Nova") — BYOK, full-access, acts on its own.

Nova uses the MEMBER's own AI key (via ``drafter.complete_json``) and a compact,
read-only snapshot of their workspace to chat about outreach and to DO things —
anything the member can do in the app. The actions it returns are a strict,
server-validated allowlist; the threads endpoint runs them within the acting
member's workspace scope (see ``api._execute_nova_actions``).

Two tiers of action:
  * Ordinary writes (create/rename lists, add/remove contacts, draft, set sender,
    pause…) execute IMMEDIATELY during the turn — no click.
  * Destructive or outbound actions (delete list/contact/campaign, suppress an
    address, activate a campaign, approve_and_send) are returned to the UI as a
    CONFIRM button; they run only when the user confirms (then the client posts
    ``{confirm: <index>}`` back and the server executes that one action).

No member identity is ever sent to the model; only the workspace snapshot
(counts, campaign/list/company names, a capped contact roster) and conversation.
"""
from __future__ import annotations

import json

from . import drafter, models

PERSONA = "Nova"

# Allowlisted action types Nova may take. Write actions are executed server-side
# during the turn (api._execute_nova_actions); nav actions are links for the UI.
# Nothing here sends email or approves a draft — that stays behind human review.
ACTION_TYPES = (
    # lists
    "create_list", "rename_list", "delete_list",
    "add_to_list", "remove_from_list",
    # contacts
    "create_contact", "delete_contact",
    # campaigns
    "create_campaign", "rename_campaign", "delete_campaign",
    "generate_drafts", "set_campaign_from", "set_campaign_status",
    "approve_and_send",
    # misc
    "find_people", "suppress_address", "navigate",
)

# Actions that are destructive or send email reach the user as an explicit
# confirm button instead of running on their own. Everything else (plain
# writes) Nova carries out immediately. Navigation actions are links.
CONFIRM_TYPES = ("delete_list", "delete_contact", "delete_campaign",
                 "suppress_address", "approve_and_send")
NAV_TYPES = ("navigate", "find_people")

_NAV_ROUTES = {
    "#/home", "#/campaigns", "#/review", "#/contacts", "#/companies",
    "#/prospect", "#/domain", "#/suppressions", "#/mailbox", "#/settings",
}

_SYSTEM = (
    "You are Nova, the friendly, concise assistant inside an email outreach app. "
    "You help the user run their outreach: understanding their workspace, planning "
    "campaigns, and taking action on your own. You are warm and direct, never "
    "verbose.\n\n"
    "HOW YOU ACT:\n"
    "- You can do anything the user can do in the app, through the actions below, "
    "and you carry them out yourself — the user does not click buttons.\n"
    "- Ordinary changes (creating/renaming lists, adding or removing contacts, "
    "drafting, setting a sender, pausing) are carried out IMMEDIATELY when you "
    "include them — do NOT ask first. Speak as if done (\"I've created…\", \"I've "
    "added…\").\n"
    "- Destructive or outbound actions — deleting a list, contact or campaign; "
    "suppressing an address; activating a campaign; approve_and_send — need ONE "
    "spoken confirmation. The FIRST time you propose such a thing, DO NOT include "
    "the action: instead ask the user plainly in your reply (\"This will permanently "
    "delete the list \u201cX\u201d and its 4,200 contacts stay but the list is "
    "gone \u2014 want me to go ahead?\"). When the user's NEXT message agrees "
    "(\"yes\", \"go ahead\", \"do it\"), THEN include the action and it runs.\n"
    "- One confirmation covers the WHOLE operation, not each item. Never make the "
    "user agree per-lead. For anything spanning many contacts, use a single bulk "
    "action (add_to_list with \"all\":true or \"company_id\"; approve_and_send for a "
    "whole campaign) — one \"yes\" then does all of it, even thousands.\n"
    "- Only use actions from the allowed list, and only with real ids/names from the "
    "workspace snapshot. Never invent an id.\n"
    "- The app runs each action and appends the REAL result (with exact counts) to "
    "your reply. So never state a number you haven't verified — don't say \"added 20 "
    "contacts\"; say \"adding them to the list\" and let the result line report the "
    "count. Only claim something is done if you included the action for it.\n\n"
    "ALLOWED ACTIONS (each an object in the \"actions\" array). Use real ids/names "
    "from the snapshot; never invent an id. You may chain several in one reply, in "
    "order (e.g. create a list, THEN add contacts to it):\n"
    "  Lists:\n"
    '  {"type":"create_list","name":"<list name>"}\n'
    '  {"type":"rename_list","list_id":<int>,"name":"<new name>"}\n'
    '  {"type":"delete_list","list_id":<int>,"list_name":"<name>"}\n'
    '  {"type":"add_to_list","list_id":<int>,"list_name":"<name>","contact_ids":[<ids>]}\n'
    "     — instead of contact_ids you may pass \"all\":true (every contact) or "
    "\"company_id\":<int> (everyone at that company).\n"
    "     — if you are adding to a list you CREATE in this same reply, its id does "
    "not exist yet: OMIT list_id and pass only list_name (the exact name you used in "
    "create_list), and put create_list BEFORE add_to_list.\n"
    '  {"type":"remove_from_list","list_id":<int>,"list_name":"<name>","contact_id":<int>}\n'
    "  Contacts:\n"
    '  {"type":"create_contact","first_name":"<name>","last_name":"<name>","email":"<addr>","company_id":<int or omit>}\n'
    '  {"type":"delete_contact","contact_id":<int>,"contact_name":"<name>"}\n'
    "  Campaigns (for ALL of these, if you created the campaign in THIS same reply "
    "its id does not exist yet — omit campaign_id and pass only campaign_name, and "
    "put create_campaign first):\n"
    '  {"type":"create_campaign","name":"<campaign name>"}\n'
    '  {"type":"rename_campaign","campaign_id":<int>,"name":"<new name>"}\n'
    '  {"type":"delete_campaign","campaign_id":<int>,"campaign_name":"<name>"}\n'
    '  {"type":"generate_drafts","campaign_id":<int>,"campaign_name":"<name>"}\n'
    '  {"type":"set_campaign_from","campaign_id":<int>,"campaign_name":"<name>","from_email":"<addr>","from_name":"<name>"}\n'
    "     — the From address MUST be on the member's own sending domain. Use an "
    "address from the snapshot \"senders\" list, or build <localpart>@<domain> for a "
    "domain in \"domains\" that is verified or connected (e.g. hello@theirdomain.com). "
    "If they have no verified/connected domain, don't guess — tell them to connect one "
    "under Sending domains (navigate to #/domain) instead.\n"
    '  {"type":"set_campaign_status","campaign_id":<int>,"campaign_name":"<name>","status":"active|paused"}\n'
    '  {"type":"approve_and_send","campaign_id":<int>,"campaign_name":"<name>"}'
    " — approves the pending drafts and sends them live.\n"
    "  Other:\n"
    '  {"type":"find_people","company_id":<int>,"company_name":"<name>"}\n'
    '  {"type":"suppress_address","email":"<addr to never email>"}\n'
    '  {"type":"navigate","href":"<#/route>","label":"<short label>"}\n'
    "  Valid navigate routes: #/home #/campaigns #/review #/contacts #/companies "
    "#/prospect #/domain #/suppressions #/mailbox #/settings\n"
    "Deleting is permanent; only do it when the user clearly asks. Activating a "
    "campaign only lets already-APPROVED emails send on the next worker run; it "
    "never approves or sends anything by itself.\n\n"
    "Respond with ONLY a JSON object, no prose outside it:\n"
    '  {"intent":"<one short first-person line: what you are doing, e.g.'
    ' \'I\'ll check your workspace and set up the next step.\'>",'
    '"steps":["<short step describing your reasoning/plan>", ...],'
    '"reply":"<your final message to the user>",'
    '"actions":[<zero or more actions>]}\n'
    "Keep \"reply\" short (1-4 sentences); you may wrap key phrases in **double "
    "asterisks** to bold them. \"steps\" is how you think: 2-5 brief steps (each "
    "under ~14 words) showing what you checked and decided — like a visible trace. "
    "Use actions only when they clearly help; an empty array is fine."
)


def _snapshot(conn) -> dict:
    """Compact, read-only workspace picture passed to the model. No PII beyond
    names the member themselves created (campaign/list names)."""
    m = models.dashboard_metrics(conn)
    camps = []
    for c in models.list_campaigns(conn)[:25]:
        camps.append({"id": c["id"], "name": c.get("name") or "",
                      "status": c.get("status") or "draft",
                      "from_email": c.get("from_email") or "",
                      "drafts": c.get("message_count") or 0})
    lists = [{"id": l["id"], "name": l.get("name") or "",
              "contacts": l.get("member_count") or 0}
             for l in models.list_contact_lists(conn)[:25]]
    companies = [{"id": c["id"], "name": c.get("name") or ""}
                 for c in models.list_companies(conn)[:40]]
    # A capped roster of real contacts so Nova can reference people by id
    # (e.g. to add them to a list or delete them). Bulk ops that would touch
    # everyone / a whole company don't need these — they resolve server-side.
    people = []
    for ct in models.list_contacts(conn, limit=150):
        people.append({
            "id": ct["id"],
            "name": (f"{ct.get('first_name','')} {ct.get('last_name','')}".strip()
                     or ct.get("email") or "—"),
            "email": ct.get("email") or "",
            "company": ct.get("company_name") or "",
        })
    senders, domains = _sending_identities(conn)
    return {
        "contacts": m.get("contacts", 0),
        "companies": m.get("companies", 0),
        "campaigns_active": m.get("campaigns_active", 0),
        "needs_review": (m.get("funnel") or {}).get("pending_approval", 0),
        "sent": (m.get("funnel") or {}).get("sent", 0),
        "replied": (m.get("funnel") or {}).get("replied", 0),
        "campaigns": camps,
        "lists": lists,
        "company_list": companies,
        "people": people,
        "people_truncated": m.get("contacts", 0) > len(people),
        "senders": senders,     # ready-to-use From addresses
        "domains": domains,     # the member's sending domains
    }


def _sending_identities(conn):
    """What Nova needs to set a campaign's From on the member's own domain:
    ``senders`` are ready From addresses (verified mailboxes + domain defaults);
    ``domains`` are the member's sending domains (verified / provider-connected).
    Any address on a verified or provider-connected domain is usable as a From."""
    owner = models.current_actor()
    senders, domains, seen = [], [], set()
    try:
        from . import mailboxes
        for mb in (mailboxes.list_for(conn, owner) if owner else []):
            em = (mb.get("from_email") or "").strip()
            if (em and mb.get("status") == "active" and mb.get("smtp_verified_at")
                    and em.lower() not in seen):
                seen.add(em.lower())
                senders.append({"email": em, "name": mb.get("from_name") or "",
                                "via": "mailbox"})
    except Exception:
        pass
    try:
        rows = conn.execute(
            "SELECT domain, verified_at, provider, from_email, from_name "
            "FROM sending_domains WHERE owner_email=? OR owner_email IS NULL "
            "ORDER BY domain", (owner,)).fetchall()
        for r in rows:
            d = dict(r)
            dom = d.get("domain") or ""
            if not dom:
                continue
            domains.append({"domain": dom, "verified": bool(d.get("verified_at")),
                            "connected": bool(d.get("provider")),
                            "default_from": d.get("from_email") or ""})
            em = (d.get("from_email") or "").strip()
            if em and em.lower() not in seen:
                seen.add(em.lower())
                senders.append({"email": em, "name": d.get("from_name") or "",
                                "via": "domain"})
    except Exception:
        pass
    return senders, domains


# --- conversation compaction ------------------------------------------------
# A chat never silently loses its beginning: once it grows past the limit, the
# older turns are folded into one summary message and only the recent turns are
# kept verbatim. The summary rides along at the top of every later prompt.
COMPACT_MAX_MESSAGES = 24     # live (non-summary) messages before compacting
COMPACT_MAX_CHARS = 16000     # ...or this much text, whichever comes first
COMPACT_KEEP = 8              # recent messages kept word-for-word
SUMMARY_KIND = "summary"

_COMPACT_SYSTEM = (
    "You compress a conversation between a user and Nova, an assistant inside "
    "an email-outreach app. Write a dense summary that lets Nova continue "
    "seamlessly: what the user wants, decisions and preferences they stated, "
    "everything Nova actually did (exact names of lists, campaigns, contacts, "
    "sender addresses, counts reported), and anything still pending or awaiting "
    "the user's confirmation. Keep exact names verbatim. No preamble. "
    'Reply with JSON: {"summary": "..."} (max ~250 words).'
)


def _is_summary(msg) -> bool:
    return isinstance(msg, dict) and msg.get("kind") == SUMMARY_KIND


def needs_compaction(messages: list) -> bool:
    live = [m for m in (messages or []) if isinstance(m, dict) and not _is_summary(m)]
    if len(live) <= COMPACT_KEEP:
        return False
    chars = sum(len(str(m.get("content") or "")) for m in live)
    return len(live) > COMPACT_MAX_MESSAGES or chars > COMPACT_MAX_CHARS


def _fallback_summary(old: list) -> str:
    """Model-free digest, used when the summarising call fails — compaction
    must never block a chat."""
    lines = []
    for m in old:
        text = " ".join(str(m.get("content") or "").split())
        if not text:
            continue
        if _is_summary(m):
            lines.append(text[:1200])
        else:
            who = "User" if m.get("role") == "user" else "Nova"
            lines.append(f"{who}: {text[:160]}")
    return "\n".join(lines)[-3000:]


def compact(conn, messages: list, client=None) -> list:
    """Fold everything but the last COMPACT_KEEP messages into one summary
    message (rolling: an earlier summary is folded in too). Returns the new
    message list; returns ``messages`` unchanged when there's nothing to do."""
    if not needs_compaction(messages):
        return messages
    keep = messages[-COMPACT_KEEP:]
    # Don't start the kept tail on Nova's half of an exchange.
    while len(keep) > 2 and keep[0].get("role") != "user":
        keep = keep[1:]
    old = messages[:len(messages) - len(keep)]
    transcript = []
    for m in old:
        text = str(m.get("content") or "").strip()
        if not text:
            continue
        if _is_summary(m):
            transcript.append("Summary of even earlier conversation: " + text[:3000])
        else:
            who = "User" if m.get("role") == "user" else "Nova"
            transcript.append(f"{who}: {text[:1500]}")
    summary = ""
    try:
        raw = drafter.complete_json(conn, _COMPACT_SYSTEM,
                                    "Conversation to compress:\n" + "\n".join(transcript),
                                    client=client)
        if isinstance(raw, dict):
            summary = str(raw.get("summary") or "").strip()[:3000]
    except Exception:
        summary = ""
    if not summary:
        summary = _fallback_summary(old)
    count = sum(int(m.get("compacted") or 0) if _is_summary(m) else 1 for m in old)
    return [{"role": "assistant", "kind": SUMMARY_KIND, "content": summary,
             "compacted": count}] + keep


def _history(messages: list) -> str:
    """Serialize the conversation for the prompt: the compaction summary (if
    any) followed by the recent turns. Compaction keeps the list short, so
    nothing between the summary and now is dropped."""
    out = []
    msgs = [m for m in (messages or []) if isinstance(m, dict)]
    summary = next((m for m in msgs if _is_summary(m)), None)
    if summary and str(summary.get("content") or "").strip():
        out.append("Summary of the earlier conversation (older messages were "
                   "compacted):\n" + str(summary["content"]).strip()[:3000] + "\n")
    live = [m for m in msgs if not _is_summary(m)]
    for msg in live[-(COMPACT_MAX_MESSAGES + 2):]:
        role = "User" if msg.get("role") == "user" else "Nova"
        content = str(msg.get("content") or "").strip()
        if content:
            out.append(f"{role}: {content[:2000]}")
    return "\n".join(out)


def _prompt(snapshot: dict, messages: list) -> str:
    return (
        "Workspace snapshot (JSON):\n" + json.dumps(snapshot) + "\n\n"
        "Conversation so far:\n" + _history(messages) + "\n\n"
        "Reply as Nova with the JSON object."
    )


def _find(items, key, val):
    return next((x for x in items if x.get(key) == val), None)


def _valid_action(a, snapshot: dict):
    """Return a cleaned action dict if valid and allowed, else None. IDs are
    checked against the workspace snapshot so Nova can't act on something the
    member doesn't own or that it hallucinated."""
    if not isinstance(a, dict):
        return None
    t = a.get("type")
    if t not in ACTION_TYPES:
        return None
    camps = snapshot.get("campaigns", [])
    lists = snapshot.get("lists", [])
    people = snapshot.get("people", [])
    companies = snapshot.get("company_list", [])

    # ---- lists ----
    if t == "create_list":
        name = str(a.get("name") or "").strip()
        return {"type": t, "name": name[:80]} if name else None
    if t == "rename_list":
        lid = a.get("list_id")
        name = str(a.get("name") or "").strip()
        if not isinstance(lid, int) or not _find(lists, "id", lid) or not name:
            return None
        return {"type": t, "list_id": lid, "name": name[:120]}
    if t == "delete_list":
        lid = a.get("list_id")
        match = _find(lists, "id", lid) if isinstance(lid, int) else None
        return {"type": t, "list_id": lid, "list_name": match["name"]} if match else None
    if t == "add_to_list":
        # Accept a list by id (from the snapshot) OR by name — the latter lets
        # Nova add to a list it created earlier in the SAME turn, whose id isn't
        # in the snapshot yet. The name is resolved at execution time.
        lid = a.get("list_id")
        match = _find(lists, "id", lid) if isinstance(lid, int) else None
        name = str(a.get("list_name") or "").strip()
        if not match and not name:
            return None
        out = {"type": t, "list_name": (match["name"] if match else name)[:120]}
        if match:
            out["list_id"] = lid
        if a.get("all") is True:
            out["all"] = True
            return out
        comp = a.get("company_id")
        if isinstance(comp, int) and _find(companies, "id", comp):
            out["company_id"] = comp
            return out
        ids = [i for i in (a.get("contact_ids") or []) if isinstance(i, int)][:5000]
        if not ids:
            return None
        out["contact_ids"] = ids
        return out
    if t == "remove_from_list":
        lid, cid = a.get("list_id"), a.get("contact_id")
        match = _find(lists, "id", lid) if isinstance(lid, int) else None
        if not match or not isinstance(cid, int):
            return None
        return {"type": t, "list_id": lid, "list_name": match["name"], "contact_id": cid}

    # ---- contacts ----
    if t == "create_contact":
        first = str(a.get("first_name") or "").strip()
        if not first:
            return None
        email = str(a.get("email") or "").strip()
        comp = a.get("company_id")
        out = {"type": t, "first_name": first[:120],
               "last_name": str(a.get("last_name") or "").strip()[:120],
               "email": email[:200] if "@" in email else ""}
        if isinstance(comp, int) and _find(companies, "id", comp):
            out["company_id"] = comp
        return out
    if t == "delete_contact":
        cid = a.get("contact_id")
        match = _find(people, "id", cid) if isinstance(cid, int) else None
        if not match:
            return None
        return {"type": t, "contact_id": cid, "contact_name": match.get("name") or ""}

    # ---- campaigns ----
    if t == "create_campaign":
        name = str(a.get("name") or "").strip()
        return {"type": t, "name": name[:120]} if name else None
    if t == "rename_campaign":
        cid = a.get("campaign_id")
        name = str(a.get("name") or "").strip()
        if not isinstance(cid, int) or not _find(camps, "id", cid) or not name:
            return None
        return {"type": t, "campaign_id": cid, "name": name[:120]}
    if t in ("delete_campaign", "generate_drafts", "set_campaign_from",
             "set_campaign_status", "approve_and_send"):
        # Reference by id (from snapshot) OR by name — the latter lets these act
        # on a campaign created earlier in the SAME turn (resolved at execution).
        cid = a.get("campaign_id")
        match = _find(camps, "id", cid) if isinstance(cid, int) else None
        cname = str(a.get("campaign_name") or "").strip()
        if not match and not cname:
            return None
        base = {"type": t, "campaign_name": (match["name"] if match else cname)[:120]}
        if match:
            base["campaign_id"] = cid
        if t in ("delete_campaign", "generate_drafts", "approve_and_send"):
            return base
        if t == "set_campaign_from":
            email = str(a.get("from_email") or "").strip()
            if "@" not in email or len(email) > 200:
                return None
            base["from_email"] = email
            base["from_name"] = str(a.get("from_name") or "").strip()[:120]
            return base
        # set_campaign_status
        status = str(a.get("status") or "").strip().lower()
        if status not in ("active", "paused"):
            return None
        base["status"] = status
        return base

    # ---- misc ----
    if t == "find_people":
        cid = a.get("company_id")
        match = _find(companies, "id", cid) if isinstance(cid, int) else None
        if not match:
            return None
        return {"type": t, "company_id": cid, "company_name": match["name"]}
    if t == "suppress_address":
        email = str(a.get("email") or "").strip().lower()
        if "@" not in email or len(email) > 200:
            return None
        return {"type": t, "email": email}
    if t == "navigate":
        href = str(a.get("href") or "").strip()
        if href not in _NAV_ROUTES:
            return None
        label = str(a.get("label") or href).strip()[:40]
        return {"type": t, "href": href, "label": label}
    return None


def respond(conn, messages: list, client=None, snapshot_fn=None) -> dict:
    """Produce Nova's reply + validated proposed actions.

    ``client`` and ``snapshot_fn`` are injectable for tests. Raises
    drafter.DraftError if the member has no AI key or the model misbehaves.
    """
    snapshot = (snapshot_fn or _snapshot)(conn)
    raw = drafter.complete_json(conn, _SYSTEM, _prompt(snapshot, messages),
                                client=client)
    if not isinstance(raw, dict):
        raise drafter.DraftError("unexpected assistant response")
    reply = str(raw.get("reply") or "").strip()
    intent = str(raw.get("intent") or "").strip()[:200]
    steps = [str(s).strip()[:160] for s in (raw.get("steps") or [])
             if str(s).strip()][:6]
    actions, dropped = [], 0
    for a in (raw.get("actions") or [])[:8]:
        cleaned = _valid_action(a, snapshot)
        if cleaned:
            actions.append(cleaned)
        elif isinstance(a, dict) and a.get("type"):
            # The model asked for something we couldn't validate (bad/invented id,
            # etc). Count it so the caller can tell the user instead of letting
            # Nova's prose claim it was done.
            dropped += 1
    if not reply and not actions:
        reply = "Sorry — I didn't catch that. Could you rephrase?"
    return {"persona": PERSONA, "intent": intent, "steps": steps,
            "reply": reply, "actions": actions, "dropped": dropped}
