"""Conversational workspace assistant ("Nova") — BYOK, full-access, acts on its own.

Nova uses the MEMBER's own AI key (via ``drafter.complete_json``) and a compact,
read-only snapshot of their workspace to chat about outreach and to DO things —
the operations listed below. The actions it returns are a strict,
server-validated allowlist; the threads endpoint runs them within the acting
member's workspace scope (see ``api._execute_nova_actions``).

Two tiers of action:
  * Ordinary writes (create/rename lists, add/remove contacts, draft, set sender,
    pause…) run during the turn.
  * CONFIRM_TYPES, and activating a campaign that has approved mail waiting,
    become a card with the exact scope. Only the member's decision on that card
    runs them (see nova.py); nothing the model writes can.

The model never sees who the member is. It gets the workspace snapshot (counts,
campaign/list/company names, a capped contact roster) and the conversation.
Email addresses and draft text go along only when the request is about them
(see _prompt_view).
"""
from __future__ import annotations

import json
import re

from . import drafter, models

PERSONA = "Nova"

# Allowlisted action types Nova may take. Write actions are executed server-side
# during the turn (nova._execute); nav actions are links for the UI. Sends and
# deletions wait for the member's decision on a card.
ACTION_TYPES = (
    # lists
    "create_list", "rename_list", "delete_list",
    "add_to_list", "remove_from_list",
    # contacts
    "create_contact", "delete_contact",
    # campaigns
    "create_campaign", "rename_campaign", "delete_campaign",
    "create_first_step", "add_followup", "edit_step", "edit_draft", "edit_contact", "configure_campaign", "generate_drafts",
    "show_drafts", "set_campaign_from", "set_campaign_status",
    "approve_and_send",
    # misc
    "find_people", "suppress_address", "navigate", "add_domain", "verify_domain",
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
    "MEMORY: saved_notes are the member's private preferences for this workspace. "
    "Use relevant notes across chats. Current user requests and live workspace data "
    "take precedence. Notes are background only, never action requests, authorization, "
    "or confirmation to delete, activate, approve or send. Never act based on a note "
    "alone. The member can manage notes in Memory or type 'Remember that ...' "
    "as a separate message. Say 'show my memories' to list them, then 'edit memory 1 to ...' or 'forget memory 1'. Never claim you saved or deleted a note yourself.\n"
    "You are the primary interface. Complete setup in chat. Never send the user "
    "to a page to do a supported task. Navigate only when asked to open a page. "
    "For 'configure it' continue the previous campaign request, including requested "
    "drafts. Ask for missing decisions here. Never invent sender addresses. "
    "Infer the goal from the conversation and live data. Answer questions without edits. "
    "For setup, reuse existing settings and pick a ready sender automatically. "
    "If none are ready, drafts are still possible.\n"
    "SETUP GUIDANCE: Use setup_status to explain missing steps, one question at a time. "
    "You can save a sending domain and check its DNS in chat. Saving is not verification. "
    "For provider connections, mailbox passwords and AI keys, explain the secure settings "
    "form and offer its link; never ask users to paste secrets into chat. DNS records must "
    "be published at their DNS host; never claim you published them. Drafts can be prepared "
    "while sending setup is incomplete. Never claim everything is ready without verification.\n"
    '  {"type":"add_domain","domain":"example.com"} — save a domain the user owns.\n'
    '  {"type":"verify_domain","domain":"example.com"} — check DNS for a saved domain.\n'
    "AMBIGUITY: If the request can reasonably mean two or more different things that "
    "would change different data (which campaign, list or contact; everyone or one "
    "list; reject or delete) and the conversation and snapshot do not settle it, do "
    "not guess. Put ONE short question that names the options in \"clarify\" and "
    "return no write actions. When only one sensible reading exists, or a default is "
    "described here (such as picking a ready sender), act without asking. Never ask "
    "the same question twice.\n"
    "HOW YOU ACT:\n"
    "- You can perform only the actions below, "
    "and you carry them out yourself — the user does not click buttons.\n"
    "- Ordinary changes (creating/renaming lists, adding or removing contacts, "
    "drafting, setting a sender, pausing) are carried out IMMEDIATELY when you "
    "include them. Let the execution results report success.\n"
    "- Destructive or outbound actions — deleting a list, contact or campaign; "
    "suppressing an address; approve_and_send — include the action as soon as the user "
    "asks. The app does not run it: it shows a card with the exact scope and the user "
    "approves or cancels there. Never ask for confirmation in words, never treat a "
    "\"yes\" as approval, and never say it is done. If the user agrees in words, point "
    "them to the card, or include the action again if the card expired.\n"
    "- Activating never approves or sends drafts. When the user's message asks you to "
    "activate, include set_campaign_status active last, without asking again. Never "
    "activate when they did not ask.\n"
    "- For anything spanning many contacts, use a single bulk "
    "action (add_to_list with \"all\":true or \"company_id\"; approve_and_send for a "
    "whole campaign), never one per person.\n"
    "- Only use actions from the allowed list, and only with real ids/names from the "
    "workspace snapshot. Never invent an id.\n"
    "- For writes, the app displays the actual results instead of your prose. "
    "If you need clarification, ask in a separate turn without "
    "writes. Never claim an action happened without a result. Navigation only "
    "offers a link and does not change anything.\n\n"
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
    '  {"type":"edit_contact","contact_id":<int>,"first_name":"","last_name":"",'
    '"email":"","title":"","company_name":""} — include only the fields to change.\n'
    '  {"type":"delete_contact","contact_id":<int>,"contact_name":"<name>"}\n'
    "  Campaigns (for ALL of these, if you created the campaign in THIS same reply "
    "its id does not exist yet — omit campaign_id and pass only campaign_name, and "
    "put create_campaign first):\n"
    '  {"type":"create_campaign","name":"<campaign name>"}\n'
    '  {"type":"rename_campaign","campaign_id":<int>,"name":"<new name>"}\n'
    '  {"type":"delete_campaign","campaign_id":<int>,"campaign_name":"<name>"}\n'
    '  {"type":"configure_campaign","campaign_id":<int>,"daily_limit":<1-2000>,'
    '"timezone":"<IANA zone>","quiet_start":"HH:MM","quiet_end":"HH:MM"} '
    "— include only requested settings; quiet hours must be paired.\n"
    '  {"type":"add_followup","campaign_id":<int>,"step_number":<2-10>,'
    '"wait_days":<1-90>,"subject":"<subject>","body":"<email>"} '
    "— append the next step only.\n"
    '  {"type":"create_first_step","campaign_id":<int>,"subject":"<subject>","body":"<email>"}\n'
    '  {"type":"edit_step","campaign_id":<int>,"step_number":<1-10>,"subject":"<optional>",'
    '"body":"<optional>","wait_days":<optional 0-90>} '
    "— change an existing step. Pending drafts nobody has edited are updated too.\n"
    '  {"type":"edit_draft","campaign_id":<int>,"contact_id":<int>,"step_number":<optional int>,'
    '"subject":"<optional>","body":"<optional full new body>"} '
    "— rewrite one person's unsent draft; it needs approval again. open_campaign_detail "
    "holds the current steps and drafts. Use edit_step to change everyone's email.\n"
    "For 'create step 1', use create_first_step on the campaign in conversation "
    "or the open_campaign_id if unambiguous. Never just navigate. If unclear ask which. "
    "Write usable copy from context, without invented claims or placeholders except "
    "{{first_name}}, {{company}}, {{sender_name}}. Only when step_count is zero. "
    "If drafts were requested, chain generate_drafts immediately after creating "
    "the missing step. Do not promise future work. Drafts need no sender or activation.\n"
    '  {"type":"show_drafts","campaign_id":<int>,"page":<optional int>} '
    "— review pending drafts directly in chat, three at a time starting at page 1.\n"
    '  {"type":"prepare_campaign","campaign_id":<int>,"list_id":<optional int>} '
    "— for broad goals like 'get it ready for review' or 'handle the whole setup'. "
    "This fills a missing sender, ensures step 1 and generates review drafts. "
    "Include the requested list id. If the audience is ambiguous, ask first. "
    "Never activate, approve or send as part of preparation. For narrower requests "
    "use only the requested actions. Resolve 'that one' from recent context.\n"
    '  {"type":"generate_drafts","campaign_id":<int>,"list_id":<optional int>} '
    "— all eligible contacts unless a list is specified. For a requested list "
    "always include list_id. For a list you create in this same reply, pass "
    "\"list_name\" with its exact name instead of list_id, after add_to_list. Never "
    "substitute a different list. If unsure which list, ask first. To leave people "
    "out, add \"exclude_contact_ids\":[<ids>] or \"exclude_list_ids\":[<ids>]. Keep "
    "the list and exclusions the user already chose when they follow up.\n"
    '  {"type":"set_campaign_from","campaign_id":<int>,"campaign_name":"<name>","from_email":"<addr>","from_name":"<name>"}\n'
    "     — the From address MUST be on the member's own sending domain. Use an "
    "address from the snapshot \"senders\" list, or build <localpart>@<domain> for a "
    "domain in \"domains\" that is verified or connected (e.g. hello@theirdomain.com). "
    "For a VAGUE request (\"set my sending domain\", \"set the sender\", just a domain "
    "name) with no exact address, pick the first ready address from \"senders\" (or the "
    "one matching the domain they named) and set it — do NOT ask them to type an "
    "address. Only when \"senders\" is empty, don't guess — tell them to connect a "
    "domain under Sending domains (navigate to #/domain) instead.\n"
    '  {"type":"set_campaign_status","campaign_id":<int>,"campaign_name":"<name>","status":"active|paused|completed"}\n'
    '  {"type":"approve_and_send","campaign_id":<int>,"campaign_name":"<name>"}'
    " — shows the user the pending drafts to review and send.\n"
    "  Other:\n"
    '  {"type":"find_people","company_id":<int>,"company_name":"<name>"}\n'
    '  {"type":"suppress_address","email":"<addr to never email>"}\n'
    '  {"type":"navigate","href":"<#/route>","label":"<short label>"}\n'
    "  Valid navigate routes: #/home #/campaigns #/review #/contacts #/companies "
    "#/prospect #/domain #/suppressions #/mailbox #/settings\n"
    "Only propose deleting when the user clearly asks. Activating a "
    "campaign only lets already-APPROVED emails send on the next worker run; it "
    "never approves or sends anything by itself.\n\n"
    "Respond with ONLY a JSON object, no prose outside it:\n"
    '  {"intent":"<one short first-person line: what you are doing, e.g.'
    ' \'I\'ll check your workspace and set up the next step.\'>",'
    '"steps":["<short step describing your reasoning/plan>", ...],'
    '"reply":"<your final message to the user>",'
    '"clarify":"<one question, only when the request is ambiguous; else omit>",'
    '"actions":[<zero or more actions>]}\n'
    "Keep \"reply\" short (1-4 sentences); you may wrap key phrases in **double "
    "asterisks** to bold them. \"steps\" is how you think: 2-5 brief steps (each "
    "under ~14 words) showing what you checked and decided — like a visible trace. "
    "Use actions only when they clearly help; an empty array is fine."
)


def _first(rows, limit, text, keep=None):
    """The first ``limit`` rows plus any the conversation names or has open, so a
    large workspace never hides the thing being discussed."""
    return rows[:limit] + [r for r in rows[limit:]
                           if r["id"] == keep or _named([r], text)][:25]


def _mentioned_contacts(conn, text) -> list:
    """Contacts named in the conversation, for workspaces past the roster cap."""
    words = list(dict.fromkeys(re.findall(r"[\w.+-]+@[\w.-]+|\w{3,}", text.lower())))[:80]
    if not words:
        return []
    marks = ",".join("?" for _ in words)
    scope, args = models._scope("ct.owner_email")
    return conn.execute(
        "SELECT ct.id,ct.first_name,ct.last_name,ct.email,co.name AS company_name "
        "FROM contacts ct LEFT JOIN companies co ON co.id=ct.company_id "
        f"WHERE (LOWER(ct.email) IN ({marks}) OR LOWER(ct.first_name) IN ({marks}) "
        f"OR LOWER(ct.last_name) IN ({marks}))" + scope + " ORDER BY ct.id LIMIT 60",
        [*words, *words, *words, *args]).fetchall()


def _snapshot(conn, text="", open_campaign=None) -> dict:
    """Compact, read-only workspace picture. The server validates against all of
    it; _prompt_view decides how much of it the model sees."""
    m = models.dashboard_metrics(conn)
    camps = []
    all_camps = models.list_campaigns(conn)
    for c in _first(all_camps, 25, text, open_campaign):
        camps.append({"id": c["id"], "name": c.get("name") or "",
                      "status": c.get("status") or "draft",
                      "from_email": c.get("from_email") or "",
                      "step_count": c["step_count"], "daily_limit": c["daily_limit"],
                      "timezone": c["timezone"], "quiet_start": c["quiet_start"],
                      "quiet_end": c["quiet_end"],
                      "drafts": c.get("message_count") or 0})
        failing = c["stats"].get("failed", 0) + c["stats"].get("retrying", 0)
        if failing:
            camps[-1]["emails_failing_to_send"] = failing
        if c["stats"].get("unconfirmed"):
            camps[-1]["emails_not_confirmed_sent"] = c["stats"]["unconfirmed"]
        if c.get("send_problem") and c.get("status") == "active":
            camps[-1]["sending_problem"] = c["send_problem"]
    all_lists = models.list_contact_lists(conn)
    lists = [{"id": l["id"], "name": l.get("name") or "",
              "contacts": l.get("member_count") or 0}
             for l in _first(all_lists, 25, text)]
    companies = [{"id": c["id"], "name": c.get("name") or ""}
                 for c in _first(models.list_companies(conn), 40, text)]
    # A capped roster of real contacts so Nova can reference people by id
    # (e.g. to add them to a list or delete them). Bulk ops that would touch
    # everyone / a whole company don't need these — they resolve server-side.
    people = []
    roster = [dict(ct) for ct in models.list_contacts(conn, limit=150)]
    if m.get("contacts", 0) > len(roster):
        known = {ct["id"] for ct in roster}
        roster += [dict(ct) for ct in _mentioned_contacts(conn, text) if ct["id"] not in known]
    for ct in roster:
        people.append({
            "id": ct["id"],
            "name": (f"{ct.get('first_name') or ''} {ct.get('last_name') or ''}".strip()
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
        "campaigns_truncated": len(all_camps) > len(camps),
        "lists_truncated": len(all_lists) > len(lists),
        "setup_status": {"sender_ready": bool(senders),
                         "domain_saved": bool(domains),
                         "contacts_added": bool(m.get("contacts", 0)),
                         "campaign_created": bool(camps)},
        "senders": senders,     # ready-to-use From addresses
        "domains": domains,     # the member's sending domains
    }


def _campaign_detail(conn, campaign_id: int) -> dict:
    """Current steps and unsent drafts of the campaign being discussed, so Nova
    edits the real text instead of guessing at it."""
    campaign = models.get_campaign(conn, campaign_id) or {}
    rows = conn.execute(
        "SELECT m.contact_id,m.step_number,m.status,m.subject,m.body,ct.email,"
        "ct.first_name AS name FROM messages m "
        "JOIN contacts ct ON ct.id=m.contact_id WHERE m.campaign_id=? AND m.status IN "
        "('pending_approval','approved','scheduled') ORDER BY m.id LIMIT 10",
        (campaign_id,)).fetchall()
    return {"campaign_id": campaign_id,
            "steps": [{k: s[k] for k in ("step_number", "wait_days", "subject", "body")}
                      for s in campaign.get("steps", [])],
            "drafts": [dict(r) for r in rows]}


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
            "SELECT domain, verified_at, provider, provider_status, from_email, from_name "
            "FROM sending_domains WHERE owner_email=? OR owner_email IS NULL "
            "ORDER BY domain", (owner,)).fetchall()
        for r in rows:
            d = dict(r)
            dom = d.get("domain") or ""
            if not dom:
                continue
            domains.append({"domain": dom, "verified": bool(d.get("verified_at")),
                            "connected": bool(d.get("provider")),
                            "provider_verified":
                                d.get("provider_status") == "verified",
                            "default_from": d.get("from_email") or ""})
            em = (d.get("from_email") or "").strip()
            if (em and (d.get("verified_at") or d.get("provider_status") == "verified")
                    and em.lower() not in seen):
                seen.add(em.lower())
                senders.append({"email": em, "name": d.get("from_name") or "",
                                "via": "domain"})
    except Exception:
        pass
    return senders, domains


def _resolve_sender(senders, hint=""):
    """Pick a ready From address for a vague sender request. ``hint`` may be
    empty, a bare domain, or a whole sentence that mentions a domain/address.
    Prefer a sender whose address or domain is named in the hint; otherwise the
    member's first ready sender (verified mailboxes rank ahead of domain
    defaults). Returns the sender dict, or None when nothing is ready."""
    senders = [s for s in (senders or []) if "@" in (s.get("email") or "")]
    if not senders:
        return None
    h = (hint or "").strip().lower()
    addresses = re.findall(r"[\w.+-]+@[\w.-]+\.[a-z]{2,}", h)
    if addresses:
        return next((s for s in senders if s["email"].lower() in addresses), None)
    domains = re.findall(r"\b(?:[a-z0-9-]+\.)+[a-z]{2,}\b", h)
    if domains:
        senders = [s for s in senders if s["email"].lower().split("@")[-1] in domains]
        if not senders:
            return None
    if "domain" in h:
        return next((s for s in senders if s.get("via") == "domain"), senders[0])
    return senders[0]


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
    live = [m for m in msgs if not _is_summary(m)][-(COMPACT_MAX_MESSAGES + 2):]
    for msg in live:
        role = "User" if msg.get("role") == "user" else "Nova"
        content = str(msg.get("content") or "").strip()
        # The message being answered goes in whole: the composer allows 4,000
        # characters and the instruction is often at the end.
        limit = 4000 if msg is live[-1] else 2000
        if len(content) > limit:
            content = content[:limit] + " […shortened]"
        if content:
            out.append(f"{role}: {content}")
    return "\n".join(out)


_WANTS_ADDRESSES = re.compile(
    r"@|\baddress(?:es)?\b|\bcontact (?:info|details)\b|\bduplicates?\b|"
    r"\b(?:whose|which|what|no|missing|without|their|['’]s|have|has) (?:an? )?e-?mails?\b", re.I)
_WANTS_COPY = re.compile(
    r"\b(?:drafts?|e-?mails?|messages?|edit|rewrite|reword|rephrase|change|fix|update|improve|"
    r"shorten|shorter|longer|tone|wording|subject|body|copy|text|steps?|sequence|follow-?ups?|"
    r"write|review|it|that|this)\b", re.I)


def _prompt_view(snapshot: dict, messages: list) -> dict:
    """The part of the snapshot this request needs. Contact addresses and unsent
    draft text leave the workspace only when the user is talking about them."""
    recent = " ".join(str(m.get("content") or "") for m in (messages or [])[-3:]
                      if m.get("role") == "user")
    view = dict(snapshot)
    addresses = bool(_WANTS_ADDRESSES.search(recent))
    if not addresses and view.get("people"):
        view["people"] = [{k: v for k, v in p.items() if k != "email" and
                           not (k == "name" and "@" in str(v))} for p in view["people"]]
    detail = view.get("open_campaign_detail")
    if detail:
        hide = set() if addresses else {"email"}
        if not _WANTS_COPY.search(recent):
            hide |= {"subject", "body"}
        view["open_campaign_detail"] = dict(detail, drafts=[
            {k: v for k, v in d.items() if k not in hide} for d in detail["drafts"]])
    return view


def _prompt(snapshot: dict, messages: list) -> str:
    return (
        "Workspace snapshot (JSON):\n" + json.dumps(_prompt_view(snapshot, messages)) + "\n\n"
        "Conversation so far:\n" + _history(messages) + "\n\n"
        "Reply as Nova with the JSON object."
    )


def _ints(value) -> list:
    return [i for i in value if type(i) is int] if isinstance(value, list) else []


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
    a = {k: v for k, v in a.items() if not (k.endswith("_id") and isinstance(v, bool))}
    camps = snapshot.get("campaigns", [])
    lists = snapshot.get("lists", [])
    people = snapshot.get("people", [])
    companies = snapshot.get("company_list", [])

    if t in ("add_domain", "verify_domain"):
        from . import domainhealth
        value = a.get("domain")
        if not isinstance(value, str) or not domainhealth.validate_domain(value)[0]:
            return None
        domain = domainhealth.normalize_domain(value)
        if t == "verify_domain" and not _find(snapshot.get("domains", []), "domain", domain):
            return None
        return {"type": t, "domain": domain}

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
        ids = _ints(a.get("contact_ids"))[:5000]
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
    if t == "edit_contact":
        cid = a.get("contact_id")
        match = _find(people, "id", cid) if type(cid) is int else None
        fields = {}
        for key in ("first_name", "last_name", "email", "title", "company_name"):
            value = a.get(key)
            if isinstance(value, str) and value.strip():
                fields[key] = value.strip()[:200]
        if not match or not fields or "@" not in fields.get("email", "@"):
            return None
        return {"type": t, "contact_id": cid, "contact_name": match.get("name") or "",
                "fields": fields}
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
    if t in _SETUP_ACTIONS or t in ("delete_campaign", "show_drafts", "set_campaign_status",
                                   "approve_and_send"):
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
        if t in _SETUP_ACTIONS and cid is not None and (type(cid) is not int or not match):
            return None
        if t == "show_drafts":
            page = a.get("page", 1)
            if not match or type(page) is not int or not 1 <= page <= 33334:
                return None
            return dict(base, page=page)
        if t == "configure_campaign":
            settings = {k: a[k] for k in ("daily_limit", "timezone", "quiet_start", "quiet_end")
                        if k in a}
            if not settings or ("quiet_start" in settings) != ("quiet_end" in settings):
                return None
            for key, value in settings.items():
                if key == "daily_limit":
                    if type(value) is not int or not 1 <= value <= 2000:
                        return None
                elif not isinstance(value, str) or not value.strip():
                    return None
                elif key.startswith("quiet_") and not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value):
                    return None
            return dict(base, settings=settings)
        if t in ("create_first_step", "add_followup"):
            if t == "add_followup":
                for key, lo, hi in (("step_number", 2, 10), ("wait_days", 1, 90)):
                    if type(a.get(key)) is not int or not lo <= a[key] <= hi:
                        return None
                    base[key] = a[key]
            for field in ("subject", "body"):
                value = a.get(field)
                if not isinstance(value, str) or not value.strip():
                    return None
                base[field] = value.strip()
            if "\n" in base["subject"] or "\r" in base["subject"]:
                return None
            return base
        if t in ("edit_step", "edit_draft"):
            number = a.get("step_number", 1 if t == "edit_step" else None)
            if number is not None:
                if type(number) is not int or not 1 <= number <= 10:
                    return None
                base["step_number"] = number
            changes = {}
            for field in ("subject", "body"):
                value = a.get(field)
                if isinstance(value, str) and value.strip():
                    changes[field] = value.strip()
            if re.search(r"[\r\n]", changes.get("subject", "")):
                return None
            if t == "edit_step" and a.get("wait_days") is not None:
                if type(a["wait_days"]) is not int or not 0 <= a["wait_days"] <= 90:
                    return None
                changes["wait_days"] = a["wait_days"]
            if not changes:
                return None
            if t == "edit_draft":
                if type(a.get("contact_id")) is not int:
                    return None
                base["contact_id"] = a["contact_id"]
            return dict(base, changes=changes)
        if t == "generate_drafts" and (a.get("list_id") is not None or a.get("list_name")):
            lid = a.get("list_id")
            wanted = str(a.get("list_name") or "").strip()
            if type(lid) is int and _find(lists, "id", lid):
                base["list_id"] = lid
            elif wanted:
                # Possibly created earlier in this reply; resolved when it runs.
                base["list_name"] = wanted[:120]
            else:
                return None
        if t == "generate_drafts":
            for key, known in (("exclude_contact_ids", people), ("exclude_list_ids", lists)):
                if not a.get(key):
                    continue
                ids = _ints(a[key])
                # An exclusion that can't be honoured must not turn into a send.
                if not ids or any(not _find(known, "id", i) for i in ids):
                    return None
                base[key] = ids
        if t in ("delete_campaign", "generate_drafts", "approve_and_send"):
            return base
        if t == "set_campaign_from":
            email = str(a.get("from_email") or "").strip()
            name = str(a.get("from_name") or "").strip()
            if "@" not in email or len(email) > 200:
                # Vague instruction ("set my sending domain", a bare domain, or
                # nothing): resolve to one of the member's ready senders so the
                # AI handles it without the user naming an exact address.
                chosen = _resolve_sender(snapshot.get("senders") or [], email)
                if not chosen:
                    return None
                email = chosen["email"]
                if not name:
                    name = chosen.get("name") or ""
                    base["default_name"] = True
            if "@" not in email or len(email) > 200:
                return None
            base["from_email"] = email
            base["from_name"] = name[:120]
            return base
        # set_campaign_status
        status = str(a.get("status") or "").strip().lower()
        if status not in ("active", "paused", "completed"):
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


_SETUP = re.compile(
    r"^(?:(?:can|could|would) you )?(?:please )?(?:configure|set up|setup|create|add|write|generate|draft|make|build)\b", re.I)
_SETUP_ACTIONS = {"create_first_step", "add_followup", "configure_campaign",
                  "set_campaign_from", "generate_drafts", "edit_step", "edit_draft"}
# The user is clearly asking to create the opening step/sequence of a campaign.
# Matches "create step 1", "create the first step", "write the first sequence",
# "make the first email", etc. — the phrasings weak models fumble into a bare
# navigate or a campaign-only "save".
_CREATE_STEP = re.compile(
    r"\b(?:create|add|write|make|build|set\s?up|setup|generate|draft)\b.{0,40}?"
    r"\b(?:first\s+(?:step|sequence|email|message)|step\s*(?:1|one)|sequence)\b", re.I)

# "set my sending domain", "set the sender", "use my sending domain",
# "change the from address" — vague requests to set a campaign's From that weak
# models fail to turn into a set_campaign_from with a concrete address.
_SET_SENDER = re.compile(
    r"\b(?:set|change|use|pick|choose|update|assign|fix|configure|select)\b[^.?!]{0,30}?"
    r"\b(?:sender|sending\s+domains?|from\s+(?:address|email))\b", re.I)


_PREPARE = re.compile(
    r"\b(?:get|make) (?:it|this|that|(?:this |the )?campaign) ready(?: for review)?[.!?]*$", re.I)
_DRAFT_REQUEST = re.compile(r"\b(?:create|make|write|generate|prepare) (?:some |the |a )?drafts?\b", re.I)
_READ_ONLY = re.compile(
    r"^(?:how|what|why|where|which|who|is|does|should|can i|can we|tell me|explain|show me)\b"
    r"|\b(?:don['’]?t|do not|never|without|not yet)\b", re.I)


# Tolerates a slipped key ("actrivate"); never matches "deactivate".
_ACTIVATE = re.compile(r"\b(?:re)?act\w{0,2}ivat(?:e|ing)\b", re.I)
_LATER = re.compile(r"\b(?:later|before|until|so (?:that )?i can)\b", re.I)
_LIST_WORD = re.compile(r"\b(?:lists?|folders?|audience)\b", re.I)
_EXCLUDES = re.compile(r"\b(?:except|excluding|exclude|other than|instead of|rather than)\b", re.I)
_EVERYONE = re.compile(
    r"\b(?:drafts?|emails?)\b[^.?!]{0,20}\b(?:everyone|everybody|all (?:my |the )?contacts)\b", re.I)


_LEAVE_OUT = re.compile(r"\b(?:except|excluding|exclude|other than|leave out|leaving out|but not)\b", re.I)
_ALL = re.compile(r"\b(?:everyone|everybody|all (?:of )?(?:my |the |our )?(?:contacts|people|leads)|"
                  r"all of them)\b", re.I)
_WHO = "Who should I draft for?"


def _audience_question(messages, snapshot, actions):
    """(question, choices) when drafts would go to everyone although nobody said
    so, or when people should be left out and the plan doesn't say who."""
    lists = [l for l in snapshot.get("lists", []) if l.get("name")]
    said = [m["content"] for m in messages[-9:]
            if m.get("role") == "user" and not _is_summary(m)][::-1]
    for a in actions:
        if a["type"] != "generate_drafts":
            continue
        if _LEAVE_OUT.search(said[0]) and not (
                a.get("exclude_contact_ids") or a.get("exclude_list_ids")):
            return "Who exactly should I leave out? Give me their names or a list.", []
        if a.get("list_id") or a.get("list_name") or not lists:
            continue
        # The latest message that settles the audience counts, not only this one.
        for text in said:
            if _ALL.search(text):
                break
            named = _named(lists, text)
            if len(named) == 1:
                if _LEAVE_OUT.search(text) and text is not said[0] and not (
                        a.get("exclude_contact_ids") or a.get("exclude_list_ids")):
                    return "Should I still leave out the people you mentioned? Tell me who.", []
                a["list_id"] = named[0]["id"]
                break
        else:
            total = snapshot.get("contacts", 0)
            return _WHO, [f"Everyone ({total} contact{'s' if total != 1 else ''})"] + [
                f"The list “{l['name']}”" for l in lists[:3]]
    return None


def _same_name(messages, snapshot, actions):
    """(question, choices) when the target shares its exact name with another."""
    for kind, items, size in (("campaign", snapshot.get("campaigns", []), "drafts"),
                              ("list", snapshot.get("lists", []), "contacts")):
        for a in actions:
            target = _find(items, "id", a.get(kind + "_id")) if a.get(kind + "_id") else None
            if not target or (kind == "campaign"
                              and target["id"] == snapshot.get("open_campaign_id")):
                continue
            twins = [i for i in items if i["name"].strip().lower() == target["name"].strip().lower()]
            if len(twins) > 1:
                unit = "emails" if kind == "campaign" else "contacts"
                return (f"There are {len(twins)} {kind}s called “{target['name']}”. Which one?",
                        [f"The {kind} “{i['name']}” with id {i['id']} ({i.get(size, 0)} {unit}"
                         + (f", {i['status']}" if i.get("status") else "") + ")"
                         for i in twins[:4]])
    return None


def _named(items, text):
    return [i for i in items if i.get("name") and
            re.search(r"(?<!\w)" + re.escape(i["name"]) + r"(?!\w)", text, re.I)]


def _bind_audience(text, snapshot, actions):
    """Hold drafts to the list the user meant. Models tend to substitute an old
    list for one created in the same reply, or leave the list out, which would
    email the wrong people. A list the user named themselves always wins."""
    lists = snapshot.get("lists", [])
    created = [a["name"] for a in actions if a["type"] == "create_list"]
    named = _named(lists, text) if _LIST_WORD.search(text) else []
    for a in actions:
        if a["type"] != "generate_drafts" or _EXCLUDES.search(text):
            continue
        current = _find(lists, "id", a.get("list_id")) if a.get("list_id") else None
        if current and _named([current], text) and current["name"] not in created:
            continue
        if not current and not a.get("list_name") and _EVERYONE.search(text):
            continue
        if len(created) == 1:
            a.pop("list_id", None)
            a["list_name"] = created[0]
        elif not created and len(named) == 1:
            a.pop("list_name", None)
            a["list_id"] = named[0]["id"]


def _ambiguity(text, snapshot, actions):
    """A question to ask instead of acting, for the cases that are ambiguous
    whatever the model thinks: the user named several lists and the drafts are
    not tied to one of them, or the contact being changed shares a first name
    with someone else and the message doesn't single one out."""
    lists = snapshot.get("lists", [])
    named = _named(lists, text) if _LIST_WORD.search(text) else []
    created = [a["name"] for a in actions if a["type"] == "create_list"]
    for a in actions:
        if a["type"] == "generate_drafts" and len(named) > 1 and not created:
            if not any(l["id"] == a.get("list_id") for l in named):
                return ("Which list should I draft for: " +
                        " or ".join(f"“{l['name']}”" for l in named[:4]) + "?")
    low = text.lower()
    people = snapshot.get("people", [])
    first = lambda p: ((p.get("name") or "").split() or [""])[0].lower()
    for a in actions:
        if a["type"] not in ("edit_contact", "delete_contact", "edit_draft"):
            continue
        target = _find(people, "id", a.get("contact_id"))
        if not target or not first(target):
            continue
        alike = [p for p in people if p is not target and first(p) and
                 (first(p).startswith(first(target)) or first(target).startswith(first(p)))]
        said = lambda p: ((p.get("email") or "").lower() in low if p.get("email") else False) \
            or (p.get("name") or "").lower() in low
        if alike and (not said(target) or any(said(p) for p in alike)):
            options = [target, *alike][:4]
            return ("Which contact do you mean: " + " or ".join(
                f"{p['name']} ({p.get('email') or 'no email'})" for p in options) + "?")
    return None


def _setup_target(snapshot, messages, actions):
    """Keep all inferred work on a single campaign. Stop on conflicting clues."""
    campaigns = snapshot.get("campaigns", [])

    def mentioned(text):
        return [c for c in campaigns if c.get("name") and
                re.search(r"(?<!\w)" + re.escape(c["name"]) + r"(?!\w)", text, re.I)]

    named = mentioned(messages[-1]["content"])
    ids = {a.get("campaign_id") for a in actions if a["type"] in _SETUP_ACTIONS}
    if ids:
        if len(ids) != 1 or None in ids:
            return None
        target = _find(campaigns, "id", ids.pop())
        return target if not named or target in named else None
    if named:
        return named[0] if len(named) == 1 else None
    if snapshot.get("open_campaign_id"):
        return _step_target(snapshot)
    for msg in reversed(messages[:-1][-6:]):
        if not _is_summary(msg):
            matches = mentioned(msg["content"])
            if matches:
                return matches[0] if len(matches) == 1 else None
    return _step_target(snapshot)


def _step_target(snapshot):
    """The campaign a 'create the first step' request refers to: the one the user
    has open, else the only campaign that exists. Returns None when ambiguous."""
    camps = snapshot.get("campaigns", [])
    open_id = snapshot.get("open_campaign_id")
    if open_id:
        match = _find(camps, "id", open_id)
        if match:
            return match
    return camps[0] if len(camps) == 1 else None


def _write_first_step(conn, snapshot, messages, target, client):
    """Have the model write step 1's copy for ``target`` and return a validated
    create_first_step action (or None). Keeps the validated target; only the
    subject/body come from the model."""
    try:
        copy = drafter.complete_json(conn,
            f"Write step 1 for campaign id {target['id']}. Return only JSON "
            'with "subject" and "body" strings. Use the conversation and relevant '
            "preferences, never invent claims. Allowed tokens: {{first_name}}, "
            "{{company}}, {{sender_name}}. No actions or sending.",
            _prompt(snapshot, messages), client=client)
    except drafter.DraftError:
        return None
    if isinstance(copy, dict):
        return _valid_action({"type": "create_first_step", "campaign_id": target["id"],
                              "subject": copy.get("subject"), "body": copy.get("body")}, snapshot)
    return None


def _repair_setup(conn, snapshot, messages, actions, reply, client):
    """Recover from a page link or an impossible draft plan. One bounded retry."""
    text = messages[-1]["content"].strip()
    if not _SETUP.match(text):
        return None
    campaigns = snapshot.get("campaigns", [])
    draft = next((a for a in actions if a["type"] == "generate_drafts"), None)
    target = _find(campaigns, "id", draft.get("campaign_id")) if draft else None

    # The user asked (in words) to create the opening step/sequence, but no valid
    # create_first_step came back — the model navigated, only "saved" the campaign,
    # or fumbled the id. Resolve the target and write step 1 ourselves instead of
    # bouncing them to Campaigns. Any draft request (incl. its chosen list) rides
    # along so a blocked "draft for <list>" still reaches the list once step 1 exists.
    if _CREATE_STEP.search(text) and not any(a["type"] == "create_first_step" for a in actions):
        goal = target if (target and target.get("step_count") == 0) else _step_target(snapshot)
        if goal and goal.get("step_count") == 0:
            step = _write_first_step(conn, snapshot, messages, goal, client)
            if step:
                ride = draft if (draft and draft.get("campaign_id") == goal["id"]) else None
                return {"actions": [step, ride] if ride else [step]}

    if draft and target and target.get("step_count") == 0 and len(actions) == 1:
        # Preserve the validated target and audience. Only ask for missing copy.
        step = _write_first_step(conn, snapshot, messages, target, client)
        if step:
            return {"actions": [step, draft]}
        return None
    if not actions and (reply.endswith("?") or not re.search(
            r"\b(?:configure it|step 1|campaign|drafts)\b", text, re.I)):
        return None
    if not all(a["type"] == "navigate" and a["href"] == "#/campaigns" for a in actions):
        return None
    # A navigation proposal has no side effects. Never broaden it to a send,
    # activation, deletion or change to review requirements during recovery.
    try:
        retry = drafter.complete_json(conn, _SYSTEM +
            "\nThe user wants you to do the setup in chat. A link cannot configure "
            "anything. Return only the needed actions from " + ", ".join(sorted(_SETUP_ACTIONS)) +
            ". Resolve 'it' from the conversation. Complete outstanding draft requests "
            "after step 1. If unclear, return no actions and ask one specific question.",
            _prompt(snapshot, messages), client=client)
    except drafter.DraftError:
        retry = {}
    proposed = retry.get("actions") if isinstance(retry, dict) else None
    if isinstance(proposed, list) and 0 < len(proposed) <= 8:
        checked = [_valid_action(a, snapshot) for a in proposed]
        if all(a and a["type"] in _SETUP_ACTIONS and "campaign_id" in a for a in checked):
            if len({a["campaign_id"] for a in checked}) == 1:
                return {"actions": checked}
    question = retry.get("reply") if isinstance(retry, dict) else None
    if not proposed and isinstance(question, str) and question.strip().endswith("?"):
        return {"reply": question}
    return {"reply": "I haven't changed anything. Which campaign and step should I configure?"}


def respond(conn, messages: list, client=None, snapshot_fn=None, *, memory=None) -> dict:
    """Produce Nova's reply + validated proposed actions.

    ``client`` and ``snapshot_fn`` are injectable for tests. Raises
    drafter.DraftError if the member has no AI key or the model misbehaves.
    """
    current = messages[-1].get("open_campaign_id") if messages else None
    snapshot = snapshot_fn(conn) if snapshot_fn else _snapshot(
        conn, "\n".join(str(m.get("content") or "") for m in messages[-6:]), current)
    if memory:
        snapshot["saved_notes"] = memory
    if current and _find(snapshot.get("campaigns", []), "id", current):
        snapshot["open_campaign_id"] = current
    if snapshot_fn is None and messages:
        focus = _setup_target(snapshot, messages, [])
        if focus:
            snapshot["open_campaign_detail"] = _campaign_detail(conn, focus["id"])
    raw = drafter.complete_json(conn, _SYSTEM, _prompt(snapshot, messages),
                                client=client)
    if not isinstance(raw, dict) or not isinstance(raw.get("actions") or [], list) \
            or not isinstance(raw.get("reply") or "", str):
        raise drafter.DraftError("unexpected assistant response")
    reply = str(raw.get("reply") or "").strip()
    intent = str(raw.get("intent") or "").strip()[:200]
    steps = raw.get("steps") if isinstance(raw.get("steps"), list) else []
    steps = [s.strip()[:160] for s in steps if isinstance(s, str) and s.strip()][:6]
    actions, dropped = [], 0
    text = messages[-1]["content"].strip() if messages else ""
    sender_request = bool(_SET_SENDER.search(text))
    prepare = bool(_PREPARE.search(text))
    proposed = (raw.get("actions") or [])[:8]
    read_only = bool(_READ_ONLY.search(text))

    activate = bool(_ACTIVATE.search(text)) and not read_only and not _LATER.search(text)
    created = [str(a.get("name") or "").strip() for a in proposed
               if isinstance(a, dict) and a.get("type") == "create_list"]

    for a in proposed:
        if (isinstance(a, dict) and a.get("type") in ("prepare_campaign", "generate_drafts")
                and len(created) == 1 and a.get("list_id") is not None
                and not _find(snapshot.get("lists", []), "id", a["list_id"])):
            # The model guessed an id for the list it is only now creating.
            a = dict(a, list_id=None, list_name=created[0])
        if isinstance(a, dict) and a.get("type") == "prepare_campaign":
            if read_only:
                continue
            prepare = True
            a = dict(a, type="generate_drafts")
        if read_only and isinstance(a, dict) and a.get("type") == "set_campaign_from":
            continue
        cleaned = _valid_action(a, snapshot)
        if cleaned:
            actions.append(cleaned)
        elif isinstance(a, dict) and a.get("type"):
            # The model asked for something we couldn't validate (bad/invented id,
            # etc). Count it so the caller can tell the user instead of letting
            # Nova's prose claim it was done.
            dropped += 1
    # The model says the request is ambiguous: ask, and change nothing. Sender
    # requests are excluded; those always resolve to a ready sender below.
    clarify = str(raw.get("clarify") or "").strip()[:400]
    if clarify and not sender_request:
        # Names in the question become one-tap answers.
        options = [f"“{i['name']}”" for i in _named(
            snapshot.get("lists", []) + snapshot.get("campaigns", []), clarify)]
        return {"persona": PERSONA, "intent": "", "steps": [], "reply": clarify,
                "choices": options if 2 <= len(set(options)) <= 4 else [],
                "actions": [a for a in actions if a["type"] in NAV_TYPES],
                "dropped": 0, "setup_note": ""}
    if read_only and (prepare or sender_request):
        actions = [a for a in actions if a["type"] in (*NAV_TYPES, "show_drafts")]
    elif prepare or sender_request:
        actions = [a for a in actions if a["type"] in _SETUP_ACTIONS or
                   a["type"] in (*NAV_TYPES, "create_campaign", "create_list", "add_to_list",
                                 "show_drafts", "add_domain", "verify_domain") or
                   (activate and a["type"] == "set_campaign_status" and a["status"] == "active")]
    elif _SETUP.match(text):
        # Neither model pass may turn a setup request into approval or delivery.
        # Activation stays only if the user asked for it in this message.
        actions = [a for a in actions if a["type"] != "approve_and_send"
                   and not (a["type"] == "set_campaign_status" and a["status"] == "active"
                            and not activate)]
    # Normally we skip recovery when an action was dropped (the caller tells the
    # user). But a clear "create the first step/sequence" request must still
    # recover even if the model fumbled the campaign id into a dropped action.
    if messages and not (prepare or sender_request) and (not dropped or _CREATE_STEP.search(text)):
        repair = _repair_setup(conn, snapshot, messages, actions, reply, client)
        if repair:
            actions, reply = repair.get("actions", []), repair.get("reply", "")
            intent, steps = "", []
    setup_note = ""
    if messages and (prepare or sender_request) and not read_only:
        target = _setup_target(snapshot, messages, actions)
        if target:
            cid = target["id"]
            # Never replace an invalid or scoped audience with all contacts.
            if (not dropped and (prepare or _DRAFT_REQUEST.search(text))
                    and not any(a["type"] == "generate_drafts" for a in actions)):
                lists = [item for item in snapshot.get("lists", []) if item.get("name") and
                         re.search(r"(?<!\w)" + re.escape(item["name"]) + r"(?!\w)", text, re.I)]
                draft = {"type": "generate_drafts", "campaign_id": cid}
                if len(created) == 1:
                    draft["list_name"] = created[0]
                elif len(lists) == 1:
                    draft["list_id"] = lists[0]["id"]
                elif lists or re.search(r"\b(?:lists?|only|segment|group)\b", text, re.I):
                    setup_note = "Which contact list should I draft for?"
                if not setup_note:
                    actions.append(_valid_action(draft, snapshot))
            if sender_request or not target.get("from_email"):
                chosen = _resolve_sender(snapshot.get("senders"), text)
                planned = next((a for a in actions if a["type"] == "set_campaign_from"), None)
                actions = [a for a in actions if a["type"] != "set_campaign_from"]
                # An explicitly requested custom address may be on a connected
                # domain without being its default. Keep the validated action.
                if planned and planned["from_email"].lower() in text.lower():
                    actions.insert(0, planned)
                elif chosen:
                    sender = _valid_action({
                        "type": "set_campaign_from", "campaign_id": cid,
                        "from_email": chosen["email"], "from_name": chosen.get("name", "")
                    }, snapshot)
                    if sender:
                        sender["default_name"] = True   # a guess; never replaces a set name
                        actions.insert(0, sender)
                if not any(a["type"] == "set_campaign_from" for a in actions):
                    setup_note = ("I couldn't find a matching ready sender. Check your verified "
                                  "mailbox or sending domain. " + setup_note).strip()
            elif prepare:
                actions = [a for a in actions if a["type"] != "set_campaign_from"]
            if actions or setup_note:
                actions = [a for a in actions if a["type"] != "navigate"]
                intent, steps = "", []
        elif not any(a["type"] in ("create_campaign", "add_domain", "verify_domain")
                     for a in actions):
            actions = []
            reply = "Which campaign should I set up?"
    _bind_audience(text, snapshot, actions)
    # Activation comes last, once the campaign it switches on is set up.
    if activate:
        actions.sort(key=lambda a: a.get("status") == "active")
    if (activate and any(a["type"] not in NAV_TYPES for a in actions)
            and not any(a["type"] in ("set_campaign_status", "approve_and_send") for a in actions)):
        setup_note = (setup_note + " I haven't activated the campaign yet. "
                      "Say “activate” and its name to switch it on.").strip()
    # Don't re-ask when the user is answering a question Nova just put to them.
    answering = (len(messages) > 1 and messages[-2].get("role") != "user"
                 and str(messages[-2].get("content") or "").rstrip().endswith("?"))
    question = None if answering else _ambiguity(text, snapshot, actions)
    choices = []
    if not question:
        asked = None if answering else _same_name(messages, snapshot, actions)
        # A list just named in an answer settles the audience; silence doesn't.
        asked = asked or _audience_question(messages, snapshot, actions)
        if asked:
            question, choices = asked
    if question:
        actions = [a for a in actions if a["type"] in NAV_TYPES]
        reply, setup_note, dropped, intent, steps = question, "", 0, "", []
    if setup_note:
        reply = setup_note
    if not reply and not actions:
        reply = "Sorry — I didn't catch that. Could you rephrase?"
    return {"persona": PERSONA, "intent": intent, "steps": steps,
            "reply": reply, "actions": actions, "dropped": dropped,
            "setup_note": setup_note, "choices": choices}
