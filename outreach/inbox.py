"""Inbound mailbox reader: replies and bounce notices over IMAP.

This is the Sellbird-style feedback path — the sending mailbox itself is the
channel, so no provider webhook is required. Each inbound email is:

  * matched to one of our outbound messages (by the address we sent to), then
  * classified and acted on:
      - a confirmed human reply       -> stop follow-ups to that recipient
      - a confirmed hard bounce (5.x.x) -> add to the suppression list
      - anything else (soft bounce, auto-reply, daemon chatter, or mail that
        matches no outbound of ours) -> left for review, no side effect.

Idempotent: every processed email is recorded by a stable uid (its Message-ID,
else a hash of its bytes), and that uid is the gate — reprocessing the same
email does nothing. The classification/processing core takes raw bytes and is
fully unit-testable; the IMAP I/O is a thin, injectable layer.

Nothing here sends email, and it does not touch the live-sending switch.
"""
from __future__ import annotations

import hashlib
from email import message_from_bytes
from email.policy import default as _default_policy
from email.utils import parseaddr

from . import config, models
from . import db as dbmod


def is_configured() -> bool:
    """True when enough IMAP settings exist to attempt a mailbox read."""
    return bool(config.IMAP_HOST and config.IMAP_USER)


# --------------------------------------------------------------------------
# Classification (pure: takes a parsed email.message.Message)
# --------------------------------------------------------------------------

def _is_dsn(msg) -> bool:
    if msg.get_content_type() == "multipart/report" and \
            (msg.get_param("report-type") or "").lower() == "delivery-status":
        return True
    return any(p.get_content_type() == "message/delivery-status"
               for p in msg.walk())


def _parse_dsn(msg):
    """Pull (action, status, final_recipient) out of a delivery-status part.
    Robust to formatting: scans the per-recipient field lines."""
    action = status = final = None
    for part in msg.walk():
        if part.get_content_type() != "message/delivery-status":
            continue
        for line in part.as_string().splitlines():
            low = line.lower()
            if low.startswith("action:") and action is None:
                action = line.split(":", 1)[1].strip().lower()
            elif low.startswith("status:") and status is None:
                status = line.split(":", 1)[1].strip()
            elif low.startswith("final-recipient:") and final is None:
                # "Final-Recipient: rfc822; user@host"
                final = line.split(";", 1)[-1].strip()
    return action, status, final


def _is_auto_reply(msg) -> bool:
    auto = str(msg.get("Auto-Submitted", "")).strip().lower()
    if auto.startswith("auto-replied") or auto.startswith("auto-generated"):
        return True
    if msg.get("X-Autoreply") or msg.get("X-Autorespond"):
        return True
    return str(msg.get("Precedence", "")).strip().lower() in (
        "auto_reply", "bulk", "junk")


def classify(msg) -> dict:
    """Return {kind, recipient, detail}. kind is reply | bounce | ambiguous.
    recipient is the address the event concerns (sender for a reply, the
    failed address for a bounce)."""
    from_addr = parseaddr(str(msg.get("From", "")))[1].lower()
    if _is_dsn(msg):
        action, status, final = _parse_dsn(msg)
        recip = parseaddr(final or "")[1].lower() or None
        if action == "failed" and status and status.strip().startswith("5"):
            return {"kind": "bounce", "recipient": recip,
                    "detail": f"DSN status={status} action={action}"}
        # 4.x.x transient, delayed/relayed, or unparseable -> human review
        return {"kind": "ambiguous", "recipient": recip,
                "detail": f"DSN status={status or '?'} action={action or '?'}"}
    if _is_auto_reply(msg):
        return {"kind": "ambiguous", "recipient": from_addr or None,
                "detail": "auto-reply / vacation"}
    if (not from_addr) or any(d in from_addr for d in
                              ("mailer-daemon", "postmaster", "mail-daemon")):
        return {"kind": "ambiguous", "recipient": None,
                "detail": "daemon / non-DSN notice"}
    return {"kind": "reply", "recipient": from_addr, "detail": "reply"}


# --------------------------------------------------------------------------
# Processing (idempotent; matches to an outbound before acting)
# --------------------------------------------------------------------------

_ACTION = {"reply": "replied_stopped", "bounce": "suppressed",
           "ambiguous": "review"}


def process_raw(conn, raw) -> dict:
    """Process one inbound email given as raw bytes. Idempotent by uid."""
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    msg = message_from_bytes(raw, policy=_default_policy)
    uid = str(msg.get("Message-ID", "")).strip() or \
        ("sha256:" + hashlib.sha256(raw).hexdigest())

    c = classify(msg)
    kind, recipient, detail = c["kind"], c["recipient"], c["detail"]

    # Tie the event to one of OUR outbound messages before acting on it. An
    # inbound that matches nothing we sent is not actionable -> review.
    matched = models.sent_message_to(conn, recipient) if recipient else None
    if kind in ("reply", "bounce") and matched is None:
        kind = "ambiguous"
        detail += "; no matching outbound"
    action = _ACTION[kind]

    # Idempotency gate: record first. A duplicate uid stops here, so no email
    # is ever acted on twice.
    newly = models.register_inbound(conn, uid, kind, recipient=recipient,
                                    matched_message_id=matched, action=action,
                                    detail=detail)
    if not newly:
        return {"uid": uid, "status": "duplicate"}

    if kind == "reply":
        res = models.stop_followups_for_recipient(conn, recipient)
        return {"uid": uid, "status": "processed", "kind": "reply",
                "recipient": recipient, "stopped": res["stopped"],
                "replied_message_id": res["replied_message_id"]}
    if kind == "bounce":
        models.record_delivery_event(conn, recipient, "hard_bounce",
                                     note="imap bounce notice")
        return {"uid": uid, "status": "processed", "kind": "bounce",
                "recipient": recipient}
    return {"uid": uid, "status": "review", "kind": "ambiguous",
            "recipient": recipient, "detail": detail}


def run_once(conn, messages=None) -> dict:
    """Process a batch of inbound emails. `messages` is an iterable of raw
    bytes; when omitted, messages are pulled over IMAP (requires config).
    Returns a summary with per-message results."""
    if messages is None:
        messages = _imap_pull()
    results = []
    for raw in messages:
        try:
            results.append(process_raw(conn, raw))
        except Exception as e:  # one bad message must not sink the batch
            results.append({"status": "error", "error": str(e)})
    def _n(pred):
        return sum(1 for r in results if pred(r))
    return {
        "seen": len(results),
        "replies": _n(lambda r: r.get("kind") == "reply"
                      and r.get("status") == "processed"),
        "bounces": _n(lambda r: r.get("kind") == "bounce"
                      and r.get("status") == "processed"),
        "review": _n(lambda r: r.get("status") == "review"),
        "duplicates": _n(lambda r: r.get("status") == "duplicate"),
        "errors": _n(lambda r: r.get("status") == "error"),
        "results": results,
    }


# --------------------------------------------------------------------------
# IMAP I/O (thin, side-effecting; not exercised by unit tests)
# --------------------------------------------------------------------------

def _imap_pull(limit: int = 200):
    """Fetch UNSEEN messages from the configured mailbox as raw bytes. Marks
    them seen as it reads (so the next run skips them)."""
    import imaplib
    if not is_configured():
        raise RuntimeError("IMAP is not configured")
    if config.IMAP_SECURITY == "ssl":
        M = imaplib.IMAP4_SSL(config.IMAP_HOST, config.IMAP_PORT)
    else:
        M = imaplib.IMAP4(config.IMAP_HOST, config.IMAP_PORT)
        if config.IMAP_SECURITY != "none":
            M.starttls()
    try:
        M.login(config.IMAP_USER, config.IMAP_PASSWORD)
        M.select(config.IMAP_MAILBOX)
        typ, data = M.search(None, "UNSEEN")
        ids = (data[0].split() if data and data[0] else [])[:limit]
        out = []
        for i in ids:
            typ, md = M.fetch(i, "(RFC822)")
            if md and md[0] and isinstance(md[0], tuple):
                out.append(md[0][1])
        return out
    finally:
        try:
            M.logout()
        except Exception:
            pass


def main(argv=None) -> int:
    import json
    if not is_configured():
        print("IMAP not configured — set OUTREACH_IMAP_HOST, OUTREACH_IMAP_USER "
              "and OUTREACH_IMAP_PASSWORD.")
        return 1
    conn = dbmod.connect()
    print(json.dumps(run_once(conn), indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
