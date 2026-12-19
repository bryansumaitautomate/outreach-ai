"""Template personalization for email subjects and bodies.

Templates use ``{{token}}`` placeholders. Tokens are resolved from a flat
context dict (built from a contact + its company). Unknown or empty tokens
fall back to a neutral default and are reported so the review queue can flag
drafts with missing personalization rather than send "Hi {{first_name}}".
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

TOKEN_RE = re.compile(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}")

# Tokens the UI advertises as available for templates.
KNOWN_TOKENS = [
    "first_name",
    "last_name",
    "full_name",
    "title",
    "company",
    "industry",
    "location",
    "sender_name",
]

# Neutral fallbacks used when a token is missing/empty. Chosen to still read
# naturally rather than leaving a blank hole in the sentence.
FALLBACKS = {
    "first_name": "there",
    "last_name": "",
    "full_name": "there",
    "title": "your team",
    "company": "your company",
    "industry": "your industry",
    "location": "",
    "sender_name": "",
}


@dataclass
class RenderResult:
    text: str
    missing: list[str] = field(default_factory=list)  # tokens that fell back
    unknown: list[str] = field(default_factory=list)  # tokens with no definition


def build_context(contact: dict, company: dict | None, sender_name: str = "") -> dict:
    """Flatten a contact + company into a template context."""
    company = company or {}
    first = (contact.get("first_name") or "").strip()
    last = (contact.get("last_name") or "").strip()
    full = (first + " " + last).strip()
    return {
        "first_name": first,
        "last_name": last,
        "full_name": full,
        "title": (contact.get("title") or "").strip(),
        "company": (company.get("name") or "").strip(),
        "industry": (company.get("industry") or "").strip(),
        "location": (contact.get("location") or company.get("location") or "").strip(),
        "sender_name": (sender_name or "").strip(),
    }


def render(template: str, context: dict) -> RenderResult:
    """Substitute ``{{token}}`` placeholders, tracking misses."""
    missing: list[str] = []
    unknown: list[str] = []

    def _sub(match: re.Match) -> str:
        token = match.group(1)
        if token in context:
            value = context.get(token) or ""
            if not value:
                if token not in missing:
                    missing.append(token)
                return FALLBACKS.get(token, "")
            return value
        # Token we don't recognise at all.
        if token not in unknown:
            unknown.append(token)
        return FALLBACKS.get(token, "")

    text = TOKEN_RE.sub(_sub, template or "")
    return RenderResult(text=text, missing=missing, unknown=unknown)


def render_message(subject_tpl: str, body_tpl: str, context: dict) -> dict:
    """Render a full message, merging token-health across subject + body."""
    subj = render(subject_tpl, context)
    body = render(body_tpl, context)
    missing = sorted(set(subj.missing) | set(body.missing))
    unknown = sorted(set(subj.unknown) | set(body.unknown))
    return {
        "subject": subj.text,
        "body": body.text,
        "missing_tokens": missing,
        "unknown_tokens": unknown,
        "needs_review": bool(missing or unknown),
    }
