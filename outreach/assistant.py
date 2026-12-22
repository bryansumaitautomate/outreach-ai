"""Conversational workspace assistant ("Nova") — BYOK, acts on its own.

Nova uses the MEMBER's own AI key (via ``drafter.complete_json``) and a compact,
read-only snapshot of their workspace to chat about outreach and to carry out
actions autonomously. The actions it returns are a strict, server-validated
allowlist; the threads endpoint executes the write actions itself (see
``api._execute_nova_actions``) within the acting member's workspace scope — no
human click required. The one hard boundary it CANNOT cross is sending email or
approving drafts: live email still goes through the human review/approval gate
unchanged, so at most Nova creates drafts, which land in the review queue like
any other. No member identity is ever sent to the model; only the workspace
snapshot (counts, campaign/list names) and the conversation.
"""
from __future__ import annotations

import json

from . import drafter, models

PERSONA = "Nova"

# Allowlisted action types Nova may PROPOSE. Each maps to an existing,
# user-triggered endpoint in the UI; nothing here writes on the server.
ACTION_TYPES = ("create_list", "create_campaign", "generate_drafts",
                "set_campaign_from", "set_campaign_status", "find_people",
                "suppress_address", "navigate")

_NAV_ROUTES = {
    "#/home", "#/campaigns", "#/review", "#/contacts", "#/companies",
    "#/prospect", "#/domain", "#/suppressions", "#/mailbox", "#/settings",
}

_SYSTEM = (
    "You are Nova, the friendly, concise assistant inside an email outreach app. "
    "You help the user run their outreach: understanding their workspace, planning "
    "campaigns, and taking action on your own. You are warm and direct, never "
    "verbose.\n\n"
    "HARD RULES:\n"
    "- You CANNOT send email and you CANNOT bypass review. Drafts you create always "
    "go to the human review queue, where the user approves every message. This is "
    "the one thing you never do without the user.\n"
    "- Everything else you do yourself: when an action clearly helps, include it and "
    "it is carried out immediately — you do NOT ask the user to confirm it. So speak "
    "as if the action is being done now (\"I'm creating…\", \"I've drafted…\"), not "
    "as a suggestion.\n"
    "- Only use actions from the allowed list. Never invent IDs — only use campaign "
    "IDs that appear in the workspace snapshot.\n\n"
    "ALLOWED ACTIONS (each an object in the \"actions\" array):\n"
    '  {"type":"create_list","name":"<list name>"}\n'
    '  {"type":"create_campaign","name":"<campaign name>"}\n'
    '  {"type":"generate_drafts","campaign_id":<int from snapshot>,"campaign_name":"<name>"}\n'
    '  {"type":"set_campaign_from","campaign_id":<int>,"from_email":"<addr>","from_name":"<name>"}\n'
    '  {"type":"set_campaign_status","campaign_id":<int>,"status":"active|paused"}\n'
    '  {"type":"find_people","company_id":<int from snapshot>,"company_name":"<name>"}\n'
    '  {"type":"suppress_address","email":"<addr to never email>"}\n'
    '  {"type":"navigate","href":"<#/route>","label":"<short label>"}\n'
    "  Valid navigate routes: #/home #/campaigns #/review #/contacts #/companies "
    "#/prospect #/domain #/suppressions #/mailbox #/settings\n"
    "Activating a campaign only lets already-APPROVED emails send on the next "
    "worker run; it never approves or sends anything by itself.\n\n"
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
                      "drafts": c.get("message_count") or 0})
    lists = [{"id": l["id"], "name": l.get("name") or "",
              "contacts": l.get("member_count") or 0}
             for l in models.list_contact_lists(conn)[:25]]
    companies = [{"id": c["id"], "name": c.get("name") or ""}
                 for c in models.list_companies(conn)[:25]]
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
    }


def _history(messages: list) -> str:
    """Serialize recent conversation turns for the prompt (last 12)."""
    out = []
    for msg in (messages or [])[-12:]:
        if not isinstance(msg, dict):
            continue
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


def _valid_action(a, snapshot: dict):
    """Return a cleaned action dict if valid and allowed, else None."""
    if not isinstance(a, dict):
        return None
    t = a.get("type")
    if t not in ACTION_TYPES:
        return None
    if t == "create_list":
        name = str(a.get("name") or "").strip()
        return {"type": t, "name": name[:80]} if name else None
    if t == "create_campaign":
        name = str(a.get("name") or "").strip()
        return {"type": t, "name": name[:120]} if name else None
    if t in ("generate_drafts", "set_campaign_from", "set_campaign_status"):
        cid = a.get("campaign_id")
        if not isinstance(cid, int):
            return None
        match = next((c for c in snapshot.get("campaigns", []) if c["id"] == cid), None)
        if not match:
            return None
        if t == "generate_drafts":
            return {"type": t, "campaign_id": cid, "campaign_name": match["name"]}
        if t == "set_campaign_from":
            email = str(a.get("from_email") or "").strip()
            if "@" not in email or len(email) > 200:
                return None
            return {"type": t, "campaign_id": cid, "campaign_name": match["name"],
                    "from_email": email,
                    "from_name": str(a.get("from_name") or "").strip()[:120]}
        # set_campaign_status
        status = str(a.get("status") or "").strip().lower()
        if status not in ("active", "paused"):
            return None
        return {"type": t, "campaign_id": cid, "campaign_name": match["name"],
                "status": status}
    if t == "find_people":
        cid = a.get("company_id")
        if not isinstance(cid, int):
            return None
        match = next((c for c in snapshot.get("company_list", []) if c["id"] == cid), None)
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
    actions = []
    for a in (raw.get("actions") or [])[:6]:
        cleaned = _valid_action(a, snapshot)
        if cleaned:
            actions.append(cleaned)
    if not reply and not actions:
        reply = "Sorry — I didn't catch that. Could you rephrase?"
    return {"persona": PERSONA, "intent": intent, "steps": steps,
            "reply": reply, "actions": actions}
