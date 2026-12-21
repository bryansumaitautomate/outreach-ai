"""AI email drafting via the Anthropic Messages API — behind a feature flag.

OFF by default (config.AI_DRAFTING). This module only SUGGESTS a subject and
body for a draft message; it never saves and never approves. The operator
reviews the suggestion in the editor and, if they choose to save it, the
normal edit path (models.update_message_content) bumps the revision and clears
approval + recipient — so a saved AI draft still requires fresh human approval
for the new revision and recipient. Live sending is unaffected and stays off.

Uses the standard library (urllib) rather than the Anthropic SDK, to keep the
app zero-dependency. The HTTP client is injectable so tests run on a mock with
synthetic data and never touch the network.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request

from . import config, models


class DraftError(RuntimeError):
    """A suggestion could not be produced. Never raised past a clear user
    message; nothing is saved."""


def is_enabled() -> bool:
    """True only when the feature flag is on AND an API key is configured."""
    return bool(config.AI_DRAFTING and config.ANTHROPIC_API_KEY)


_SYSTEM = (
    "You write concise, professional B2B cold-outreach emails. Keep the body "
    "under 120 words, specific and friendly, with one clear call to action. "
    "Write finished text — no placeholders, brackets or template tokens. "
    "Respond with ONLY a JSON object of the form "
    '{"subject": "...", "body": "..."}.'
)


def _prompt(contact: dict, company: dict, campaign: dict, step: int) -> str:
    goal = (campaign.get("description") or "").strip() \
        or "introduce our product and ask for a short call"
    lines = [
        f"Recipient first name: {contact.get('first_name') or ''}",
        f"Recipient title: {contact.get('title') or ''}",
        f"Recipient company: {company.get('name') or ''}",
        f"Company industry: {company.get('industry') or ''}",
        f"Campaign: {campaign.get('name') or ''}",
        f"Sequence step: {step}",
        f"Goal of this email: {goal}",
    ]
    return "Write the outreach email.\n" + "\n".join(lines)


def _anthropic_client(system: str, prompt: str) -> str:
    """Default client: POST to the Anthropic Messages API via stdlib urllib.
    Returns the assistant's text. Raises DraftError on any failure."""
    payload = json.dumps({
        "model": config.AI_MODEL,
        "max_tokens": config.AI_MAX_TOKENS,
        "system": system,
        "messages": [{"role": "user", "content": prompt}],
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages", data=payload, method="POST",
        headers={
            "content-type": "application/json",
            "x-api-key": config.ANTHROPIC_API_KEY,
            "anthropic-version": "2023-06-01",
        })
    try:
        with urllib.request.urlopen(req, timeout=config.AI_TIMEOUT) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, ValueError, OSError) as e:
        raise DraftError(f"Anthropic request failed: {e}") from e
    parts = data.get("content") or []
    text = "".join(p.get("text", "") for p in parts
                   if isinstance(p, dict) and p.get("type") == "text")
    if not text.strip():
        raise DraftError("empty response from the model")
    return text


def _parse(text: str) -> tuple[str, str]:
    """Pull (subject, body) from the model text, tolerating code fences or a
    little surrounding prose."""
    s = text.strip()
    if s.startswith("```"):
        s = s.strip("`")
    try:
        obj = json.loads(s)
    except ValueError:
        i, j = s.find("{"), s.rfind("}")
        if i == -1 or j == -1 or j < i:
            raise DraftError("could not parse the model output as JSON")
        try:
            obj = json.loads(s[i:j + 1])
        except ValueError as e:
            raise DraftError(f"could not parse the model output: {e}") from e
    if not isinstance(obj, dict):
        raise DraftError("model output was not a JSON object")
    subject = str(obj.get("subject", "")).strip()
    body = str(obj.get("body", "")).strip()
    if not subject or not body:
        raise DraftError("model output was missing subject or body")
    return subject, body


def draft_fields(contact: dict, company: dict, campaign: dict, step: int = 1,
                 client=None) -> dict:
    """Return an AI-written {"subject","body"} from raw context (no saved
    message needed). Used both by the per-message suggestion and by bulk
    auto-drafting. Does NOT save or approve. Raises DraftError on any failure.
    `client` is a callable (system, prompt) -> text, injected by tests."""
    if not is_enabled():
        raise DraftError("AI drafting is disabled — set OUTREACH_AI_DRAFTING=1 "
                         "and OUTREACH_ANTHROPIC_API_KEY to enable it.")
    client = client or _anthropic_client
    text = client(_SYSTEM, _prompt(contact or {}, company or {},
                                   campaign or {}, step or 1))
    subject, body = _parse(text)
    # Trim to the editor's field limits so the suggestion stays saveable.
    return {"subject": subject[:500], "body": body[:5000]}


def draft_for_message(conn, message_id: int, client=None) -> dict:
    """Return a suggested {"subject","body"} for a saved draft message. Does
    NOT save or approve. Thin wrapper over draft_fields that loads context."""
    m = models.get_message(conn, message_id)
    if m is None:
        raise DraftError("message not found")
    contact = models.get_contact(conn, m["contact_id"]) or {}
    company = {}
    if contact.get("company_id"):
        company = models.get_company(conn, contact["company_id"]) or {}
    campaign = models.get_campaign(conn, m["campaign_id"]) or {}
    return draft_fields(contact, company, campaign,
                        m.get("step_number") or 1, client=client)
