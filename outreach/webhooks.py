"""Inbound delivery-event webhooks (bounces & spam complaints).

A sending provider (SES, SendGrid, Postmark, Mailgun, ...) POSTs delivery
events here; hard bounces and spam complaints are routed into the suppression
list via models.record_delivery_event, so no later send — manual or scheduled
— reaches that address.

SAFETY — the public endpoint is DISABLED unless BOTH are configured:
  * OUTREACH_WEBHOOK_PROVIDER names a provider in PROVIDERS below, and
  * OUTREACH_WEBHOOK_SECRET is set (consumed by that provider's signature check).
Until a provider is chosen the route is refused with 404, so no unauthenticated
caller can push suppression events. Every accepted request MUST pass the
provider's signature verification before the body is parsed or anything is
written — verification is fail-closed.

Choosing a provider = add an entry to PROVIDERS keyed by its name with:
    verify(secret, headers, raw_body) -> bool    # constant-time, fail-closed
    parse(raw_body)  -> list[(email, event_type)]
Real providers differ (AWS SES via SNS, SendGrid's ECDSA Event Webhook,
Postmark, Mailgun) — add the matching verifier when the provider is picked.
A generic HMAC-SHA256 provider is included as a concrete, tested default.
"""
from __future__ import annotations

import hashlib
import hmac
import json

from . import config, models


class WebhookError(Exception):
    """Carries the HTTP status the endpoint should return."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def _verify_hmac_sha256(secret: str, headers, raw_body: bytes) -> bool:
    """Generic HMAC-SHA256 over the exact raw request body; the lowercase hex
    digest is expected in the X-Signature header. Fail-closed on anything
    missing or malformed."""
    if not secret:
        return False
    sig = (headers.get("X-Signature") or "").strip().lower()
    if not sig:
        return False
    expected = hmac.new(secret.encode("utf-8"), raw_body,
                        hashlib.sha256).hexdigest()
    try:
        return hmac.compare_digest(sig, expected)
    except Exception:
        return False


def _parse_generic(raw_body: bytes) -> list:
    """Generic JSON payload: one event {"email","type"} or {"events":[...]}.
    'type' is a provider event name (bounce/hard_bounce/complaint/spam/
    soft_bounce/...), classified downstream by models.record_delivery_event."""
    data = json.loads(raw_body.decode("utf-8"))
    if isinstance(data, dict) and isinstance(data.get("events"), list):
        items = data["events"]
    elif isinstance(data, list):
        items = data
    else:
        items = [data]
    out = []
    for it in items:
        if not isinstance(it, dict):
            continue
        email = it.get("email") or it.get("recipient") or it.get("email_address")
        etype = it.get("type") or it.get("event") or it.get("eventType") or ""
        if email:
            out.append((str(email), str(etype)))
    return out


# name -> (verify, parse). Empty of real providers by design; the generic
# HMAC entry is a tested default that stays dormant until it is both selected
# (OUTREACH_WEBHOOK_PROVIDER=hmac_sha256) and given a secret.
PROVIDERS = {
    "hmac_sha256": (_verify_hmac_sha256, _parse_generic),
}


def is_enabled() -> bool:
    return bool(config.WEBHOOK_PROVIDER in PROVIDERS and config.WEBHOOK_SECRET)


def handle(conn, headers, raw_body: bytes) -> dict:
    """Verify and process one inbound delivery webhook.

    Raises WebhookError (with an HTTP status) when the endpoint is disabled or
    the signature fails. The signature is checked BEFORE the payload is parsed
    or any suppression is written. Malformed individual events are skipped so
    one bad entry can't drop a whole batch."""
    if not is_enabled():
        raise WebhookError(404, "delivery webhook is disabled — set "
                                "OUTREACH_WEBHOOK_PROVIDER to a supported "
                                "provider and OUTREACH_WEBHOOK_SECRET")
    verify, parse = PROVIDERS[config.WEBHOOK_PROVIDER]
    if not verify(config.WEBHOOK_SECRET, headers, raw_body):
        raise WebhookError(403, "invalid webhook signature")
    try:
        events = parse(raw_body)
    except Exception:
        raise WebhookError(400, "could not parse webhook payload")
    results = []
    for email, etype in events:
        try:
            results.append(models.record_delivery_event(
                conn, email, etype, note=f"{config.WEBHOOK_PROVIDER} webhook"))
        except ValueError:
            continue  # skip a malformed entry, keep processing the batch
    suppressed = sum(1 for r in results if r.get("suppressed"))
    return {"received": len(events), "processed": len(results),
            "suppressed": suppressed, "events": results}
