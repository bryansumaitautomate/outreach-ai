"""Live-readiness check: is this install set up to send real email safely yet?

Reports one of three states for each capability:
  * ready        — configured, and verified where a probe actually ran
  * needs_setup  — not configured, or a check failed; detail says what to do
  * unchecked    — configured enough to probe, but no probe has run

Nothing here sends email, and nothing here turns live sending on — that stays
governed solely by OUTREACH_SEND_LIVE. The report is read-only and safe to
call any time. The SMTP capability is 'unchecked' until an explicitly
authorized probe connects and logs in (still without sending); see
mailer.verify_connection. Domain auth (SPF/DKIM/DMARC) is not DNS-verified
here, so a configured domain is reported 'unchecked', never falsely 'ready'.
"""
from __future__ import annotations

from . import config, mailer, webhooks

READY = "ready"
NEEDS_SETUP = "needs_setup"
UNCHECKED = "unchecked"


def _smtp(smtp_probe=None) -> dict:
    """SMTP configuration, plus an optional authorized connect/login probe.

    smtp_probe: a no-argument callable that connects and logs in (no send) and
    raises on failure. Pass it ONLY when the user authorized a live check;
    without it, a configured mailbox is reported 'unchecked'.
    """
    if not mailer.is_configured():
        return {"status": NEEDS_SETUP,
                "detail": "No sending mailbox configured. Set OUTREACH_SMTP_HOST "
                          "and OUTREACH_SMTP_FROM (and usually OUTREACH_SMTP_USER "
                          "/ _PASSWORD)."}
    if smtp_probe is None:
        return {"status": UNCHECKED,
                "detail": f"Mailbox {config.SMTP_FROM} configured; connection not "
                          "verified. Run the authorized SMTP check to confirm "
                          "login without sending."}
    try:
        smtp_probe()
    except Exception as e:  # mailer raises MailerError; stay defensive
        return {"status": NEEDS_SETUP,
                "detail": f"SMTP connect/login failed: {e}"}
    return {"status": READY,
            "detail": f"Connected and authenticated to {config.SMTP_HOST}:"
                      f"{config.SMTP_PORT} — no message sent."}


def _domain_auth(conn) -> dict:
    """SPF / DKIM / DMARC. We list the sending domains on record but do not
    perform DNS lookups here, so a configured domain is 'unchecked' rather
    than claimed 'ready'."""
    from . import models
    s, a = models._scope()
    rows = conn.execute("SELECT domain FROM sending_domains WHERE 1=1" + s +
                        " ORDER BY role, domain", a).fetchall()
    names = [r["domain"] for r in rows]
    if not names:
        return {"status": NEEDS_SETUP,
                "detail": "No sending domain on record. Add your sending domain "
                          "and publish its SPF, DKIM and DMARC records."}
    return {"status": UNCHECKED,
            "detail": "Sending domain(s) on record (" + ", ".join(names) +
                      "); DNS not verified here. Publish and confirm "
                      "SPF/DKIM/DMARC with your DNS host."}


def _webhook() -> dict:
    """Delivery-webhook signature verification. 'ready' only when a known
    provider and its secret are both set (webhooks.is_enabled)."""
    provider = config.WEBHOOK_PROVIDER
    if webhooks.is_enabled():
        return {"status": READY,
                "detail": f"Delivery webhook enabled for '{provider}' with "
                          "signature verification."}
    missing = []
    if provider not in webhooks.PROVIDERS:
        missing.append("a supported OUTREACH_WEBHOOK_PROVIDER")
    if not config.WEBHOOK_SECRET:
        missing.append("OUTREACH_WEBHOOK_SECRET")
    return {"status": NEEDS_SETUP,
            "detail": "Delivery webhook not active — set " +
                      " and ".join(missing) + "."}


def report(conn, smtp_probe=None) -> dict:
    """Assemble the three-capability readiness report. Pass smtp_probe (e.g.
    mailer.verify_connection) only to run the authorized SMTP check."""
    checks = {
        "smtp": _smtp(smtp_probe),
        "domain_auth": _domain_auth(conn),
        "webhook": _webhook(),
    }
    statuses = [c["status"] for c in checks.values()]
    if all(s == READY for s in statuses):
        overall = READY
    elif any(s == NEEDS_SETUP for s in statuses):
        overall = NEEDS_SETUP
    else:
        overall = UNCHECKED
    return {"live_sending": mailer.is_live(), "overall": overall,
            "checks": checks}
