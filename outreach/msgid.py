"""Self-verifying Message-ID for outbound mail.

Outbound messages are sent with a Message-ID that encodes the message's own
id and a short signature:  <outreach.{id}.{sig}@{domain}> . A genuine reply
quotes it back in In-Reply-To / References, and a bounce notice embeds it in
the returned original headers — so an inbound email can be tied to the EXACT
outbound message, not merely to the recipient address (two sequences can
reach the same person, and address-only matching would pick the wrong one).

The signature is an HMAC over the id with SECRET_KEY, so a malformed or
spoofed token is rejected rather than mis-attributed.
"""
from __future__ import annotations

import hashlib
import hmac
import re

from . import config

_TOKEN_RE = re.compile(r"outreach\.(\d+)\.([0-9a-f]{8})", re.IGNORECASE)


def _key() -> bytes:
    return (config.SECRET_KEY or "outreach-dev-insecure-key").encode("utf-8")


def _sig(mid: int) -> str:
    return hmac.new(_key(), str(int(mid)).encode("utf-8"),
                    hashlib.sha256).hexdigest()[:8]


def _domain() -> str:
    frm = (config.SMTP_FROM or "").strip()
    if "@" in frm:
        return frm.rsplit("@", 1)[1].strip() or "outreach.local"
    return "outreach.local"


def make(mid: int) -> str:
    """The Message-ID header value to send message `mid` with."""
    return f"<outreach.{int(mid)}.{_sig(mid)}@{_domain()}>"


def extract(*texts) -> list[int]:
    """Outbound message ids found in the given header/body text(s), keeping
    only those whose signature verifies. De-duplicated, first-seen order."""
    found: dict[int, bool] = {}
    for text in texts:
        if not text:
            continue
        for m in _TOKEN_RE.finditer(str(text)):
            mid = int(m.group(1))
            if hmac.compare_digest(m.group(2).lower(), _sig(mid)):
                found.setdefault(mid, True)
    return list(found.keys())
