"""One-click unsubscribe links and opt-out handling.

Each recipient's unsubscribe link carries a signed token — HMAC-SHA256 over
the normalized email with config.SECRET_KEY — so it cannot be forged or
altered to opt someone else out. Clicking it adds the address to the
suppression list (reason 'opt_out'); the dispatch pass then skips it forever.
The endpoint is public (no login) — see server._handle_unsubscribe.

Standard library only.
"""
from __future__ import annotations

import base64
import hashlib
import hmac

from . import config, verify

_SIG_BYTES = 16  # truncated HMAC; 128 bits is ample for a non-secret opt-out


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _sig(email: str) -> bytes:
    return hmac.new(config.SECRET_KEY.encode("utf-8"),
                    email.encode("utf-8"), hashlib.sha256).digest()[:_SIG_BYTES]


def make_token(email: str) -> str:
    """Signed, URL-safe token identifying one email address."""
    email = verify.normalize(email) or ""
    return _b64(email.encode("utf-8")) + "." + _b64(_sig(email))


def verify_token(token: str | None) -> str | None:
    """Return the email a token vouches for, or None if missing/forged."""
    if not token or "." not in token:
        return None
    body, sig = token.rsplit(".", 1)
    try:
        email = _unb64(body).decode("utf-8")
        got = _unb64(sig)
    except (ValueError, UnicodeDecodeError):
        return None
    if not hmac.compare_digest(got, _sig(email)):
        return None
    return email or None


def link(email: str) -> str | None:
    """Absolute unsubscribe URL for an email, or None if no PUBLIC_URL is set
    (an absolute URL is required — a relative link is useless inside an email)."""
    if not config.PUBLIC_URL:
        return None
    return f"{config.PUBLIC_URL}/api/unsubscribe?u={make_token(email)}"


def footer_text(email: str) -> str:
    """Plain-text opt-out footer to append to an outgoing message, or '' when
    no absolute link can be built (PUBLIC_URL unset)."""
    url = link(email)
    if not url:
        return ""
    return ("\n\n--\n"
            "You received this because we believe it may be relevant to you. "
            "To stop receiving these emails, unsubscribe here:\n"
            f"{url}\n")
