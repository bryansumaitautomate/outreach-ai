"""Email address checks.

Two layers, clearly separated:

1. REAL, fully local checks (no network): RFC-ish syntax validation, plus
   heuristics for role accounts and known disposable domains.
2. STUBBED deliverability: this slice does NOT perform DNS/MX/SMTP probes
   (that would require network access, which is out of scope). The
   ``deliverability`` field is therefore always "not_checked" and the UI
   labels verification as syntax-only. See docs/ROADMAP.md.

Status returned by ``classify``: valid | risky | invalid
  - invalid: fails syntax
  - risky:   syntactically valid but a role account or disposable domain
  - valid:   syntactically valid, no risk heuristic triggered

"valid" here means *syntactically valid*, NOT confirmed deliverable.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

# Pragmatic address regex: one @, a local part without spaces, a domain with
# at least one dot and a 2+ char TLD. Deliberately stricter than the full
# RFC 5322 grammar (which permits quoted strings most real systems reject).
EMAIL_RE = re.compile(
    r"^(?=.{3,254}$)[A-Za-z0-9._%+\-]+@(?:[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,}$"
)

ROLE_LOCAL_PARTS = {
    "info", "sales", "support", "admin", "hello", "contact", "team",
    "office", "billing", "help", "no-reply", "noreply", "marketing",
    "careers", "jobs", "hr", "press", "webmaster", "postmaster",
}

# Small static sample. In production this would be a maintained list; kept
# short here to avoid shipping large third-party data of uncertain license.
DISPOSABLE_DOMAINS = {
    "mailinator.com", "guerrillamail.com", "10minutemail.com",
    "trashmail.com", "yopmail.com", "tempmail.com", "sharklasers.com",
}


@dataclass
class VerifyResult:
    status: str            # valid | risky | invalid
    deliverability: str    # always "not_checked" in this slice
    reasons: list[str]
    normalized: str | None


def normalize(email: str | None) -> str:
    return (email or "").strip().lower()


def classify(email: str | None) -> VerifyResult:
    norm = normalize(email)
    reasons: list[str] = []

    if not norm:
        return VerifyResult("invalid", "not_checked", ["empty"], None)

    if not EMAIL_RE.match(norm):
        return VerifyResult("invalid", "not_checked", ["bad_syntax"], norm)

    local, _, domain = norm.partition("@")

    if local in ROLE_LOCAL_PARTS:
        reasons.append("role_account")
    if domain in DISPOSABLE_DOMAINS:
        reasons.append("disposable_domain")

    status = "risky" if reasons else "valid"
    return VerifyResult(status, "not_checked", reasons, norm)
