"""Template personalization for email subjects and bodies.

Templates use ``{{token}}`` placeholders, optionally with a backup word:
``{{first_name|there}}``. Tokens are resolved from a flat context dict (built
from a contact + its company + custom variables). Unknown or empty tokens fall
back to a neutral default and are reported so the review queue can flag drafts
with missing personalization rather than send "Hi {{first_name}}".
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

TOKEN_RE = re.compile(
    r"\{\{\s*([a-zA-Z0-9_]+)\s*(?:\|([^{}]*))?\s*\}\}")
PLACEHOLDER_RE = re.compile(r"\{\{([^{}]*)\}\}")
_TOKEN_NAME_RE = re.compile(r"^[a-zA-Z0-9_]+$")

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
    "email",
    "phone",
    "linkedin",
    "website",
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
    "email": "",
    "phone": "",
    "linkedin": "",
    "website": "",
}

# Custom variable names may not shadow a ready-made token or these friendly
# aliases people might expect to be built in.
_CUSTOM_RESERVED = set(KNOWN_TOKENS) | {
    "first", "last", "name", "company_name", "company_website", "job_title",
}
CUSTOM_NAME_RE = re.compile(r"^[a-z0-9_]{1,40}$")
MAX_CUSTOM_VALUE = 2000
MAX_CUSTOM_PER_CONTACT = 100


def valid_custom_name(name) -> bool:
    return isinstance(name, str) and bool(CUSTOM_NAME_RE.match(name)) \
        and name not in _CUSTOM_RESERVED


def custom_name_error(name) -> str | None:
    """Plain reason a custom variable name is refused, or None if allowed."""
    if not isinstance(name, str) or not name:
        return "Custom variable names cannot be empty."
    if len(name) > 40:
        return "Custom variable names can be at most 40 characters."
    if not re.fullmatch(r"[a-z0-9_]+", name):
        return ("Custom variable names may use only lowercase letters, numbers "
                "and underscores.")
    if name in _CUSTOM_RESERVED:
        return f"“{name}” is reserved — choose another custom variable name."
    return None


def slugify_header(header: str, column_number: int = 1) -> str:
    """Turn a CSV header into a suggested custom variable name."""
    raw = unicodedata.normalize("NFKD", str(header or ""))
    raw = raw.encode("ascii", "ignore").decode("ascii").lower()
    slug = re.sub(r"[^a-z0-9]+", "_", raw)
    slug = slug.strip("_")[:40]
    if not slug:
        slug = f"column_{column_number}"
        slug = slug[:40]
    return slug


def unique_custom_name(header: str, column_number: int, used) -> str:
    """A suggested custom name that does not clash with used/reserved names."""
    base = slugify_header(header, column_number)
    candidate = base
    n = 2
    while not valid_custom_name(candidate) or candidate in used:
        suffix = f"_{n}"
        candidate = (base[:40 - len(suffix)] + suffix)[:40]
        n += 1
    return candidate


def merge_custom(existing: dict | None, patch: dict | None) -> dict:
    """Merge a custom patch into existing values. An empty string removes the
    name; names/values are validated like imported variables."""
    if patch is None:
        return dict(existing or {})
    if not isinstance(patch, dict):
        raise ValueError("custom variables must be an object of name -> text")
    out = dict(existing or {})
    for name, value in patch.items():
        why = custom_name_error(name)
        if why:
            raise ValueError(why)
        if not isinstance(value, str):
            raise ValueError(f"“{name}” must be text")
        if value == "":
            out.pop(name, None)
            continue
        if len(value) > MAX_CUSTOM_VALUE:
            raise ValueError(
                f"“{name}” is longer than {MAX_CUSTOM_VALUE} characters")
        out[name] = value
    if len(out) > MAX_CUSTOM_PER_CONTACT:
        raise ValueError(
            f"A contact can have at most {MAX_CUSTOM_PER_CONTACT} custom variables")
    return out


def _custom_dict(contact: dict) -> dict:
    raw = (contact or {}).get("custom")
    if isinstance(raw, dict):
        return {str(k): v for k, v in raw.items() if isinstance(v, str)}
    if isinstance(raw, str) and raw:
        import json
        try:
            loaded = json.loads(raw)
        except (ValueError, TypeError):
            return {}
        if isinstance(loaded, dict):
            return {str(k): v for k, v in loaded.items() if isinstance(v, str)}
    return {}


@dataclass
class RenderResult:
    text: str
    missing: list[str] = field(default_factory=list)  # tokens that fell back
    unknown: list[str] = field(default_factory=list)  # tokens with no definition


def build_context(contact: dict, company: dict | None, sender_name: str = "",
                  custom_names=None) -> dict:
    """Flatten a contact + company into a template context."""
    contact = contact or {}
    company = company or {}
    first = (contact.get("first_name") or "").strip()
    last = (contact.get("last_name") or "").strip()
    full = (first + " " + last).strip()
    website = ((company.get("website") or "").strip()
               or (company.get("domain") or "").strip())
    ctx = {
        "first_name": first,
        "last_name": last,
        "full_name": full,
        "title": (contact.get("title") or "").strip(),
        "company": (company.get("name") or "").strip(),
        "industry": (company.get("industry") or "").strip(),
        "location": (contact.get("location") or company.get("location") or "").strip(),
        "sender_name": (sender_name or "").strip(),
        "email": (contact.get("email") or "").strip(),
        "phone": (contact.get("phone") or "").strip(),
        "linkedin": (contact.get("linkedin") or "").strip(),
        "website": website,
    }
    # The contact's own custom values. Legacy/invalid names never shadow a
    # ready-made token.
    for name, value in _custom_dict(contact).items():
        if name not in ctx and valid_custom_name(name):
            ctx[name] = value
    # Names that exist elsewhere in the workspace count as "missing" here,
    # rather than "unknown".
    for name in custom_names or []:
        if isinstance(name, str) and name not in ctx and valid_custom_name(name):
            ctx[name] = ""
    return ctx


def _lookup(context: dict, token: str):
    """Exact match first, then lowercase (custom names are lowercase)."""
    if token in context:
        return token, context[token]
    low = token.lower()
    if low in context:
        return low, context[low]
    return None, None


def _placeholder_slug(inner: str) -> str:
    raw = unicodedata.normalize("NFKD", inner or "")
    raw = raw.encode("ascii", "ignore").decode("ascii").lower()
    return re.sub(r"[^a-z0-9]+", "_", raw).strip("_")[:40]


def render(template: str, context: dict) -> RenderResult:
    """Substitute ``{{token}}`` placeholders, tracking misses. One shared path
    handles ready-made tokens, backup words, and loosely typed names resolved
    by exact match, lowercase, or slug."""
    missing: list[str] = []
    unknown: list[str] = []

    def _sub(match: re.Match) -> str:
        inner = match.group(1)
        if "|" in inner:
            raw_name, _, raw_backup = inner.partition("|")
            backup = raw_backup.strip()
        else:
            raw_name, backup = inner, None
        name = raw_name.strip()
        if not name:
            return ""
        valid_token = bool(_TOKEN_NAME_RE.match(name))
        # Resolve exact, then lowercase, then slug (for loose names).
        key = None
        if name in context:
            key = name
        elif name.lower() in context:
            key = name.lower()
        else:
            slug = _placeholder_slug(name)
            if slug and slug in context:
                key = slug
        if key is not None:
            found = context[key]
            value = found if isinstance(found, str) else ("" if found is None else str(found))
            if not value.strip():
                if backup is not None:
                    return backup        # backup word, or "" for intentionally blank
                label = name if valid_token else key
                if label not in missing:
                    missing.append(label)
                return FALLBACKS.get(key, FALLBACKS.get(name.lower(), ""))
            return value
        # Unknown token or loose name.
        label = name if valid_token else name[:60]
        if label not in unknown:
            unknown.append(label)
        if backup is not None:
            return backup
        return FALLBACKS.get(name, "") if valid_token else ""

    text = PLACEHOLDER_RE.sub(_sub, template or "")
    return RenderResult(text=text, missing=missing, unknown=unknown)


def clean_subject(text: str) -> str:
    """Collapse line breaks/tabs/control characters to single spaces so a
    rendered value can never inject a mail header."""
    return re.sub(r"[\x00-\x1f\x7f\u0085\u2028\u2029]+", " ", text or "")


def render_message(subject_tpl: str, body_tpl: str, context: dict) -> dict:
    """Render a full message, merging token-health across subject + body."""
    subj = render(subject_tpl, context)
    body = render(body_tpl, context)
    missing = sorted(set(subj.missing) | set(body.missing))
    unknown = sorted(set(subj.unknown) | set(body.unknown))
    return {
        "subject": clean_subject(subj.text),
        "body": body.text,
        "missing_tokens": missing,
        "unknown_tokens": unknown,
        "needs_review": bool(missing or unknown),
    }
