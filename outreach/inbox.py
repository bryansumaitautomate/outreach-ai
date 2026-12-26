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
from dataclasses import dataclass
from datetime import date, timedelta
from email import message_from_bytes
from email.policy import default as _default_policy
from email.utils import parseaddr

from . import config, models, msgid
from . import db as dbmod


class InboxError(RuntimeError):
    """A mailbox could not be read or verified. Message is safe to show."""


@dataclass(frozen=True)
class ImapSettings:
    """One IMAP reading identity (env main mailbox or a per-member mailbox)."""
    host: str
    port: int = 993
    security: str = "ssl"       # ssl | starttls | none
    user: str = ""
    password: str = ""
    mailbox: str = "INBOX"

    @classmethod
    def from_config(cls) -> "ImapSettings":
        return cls(host=config.IMAP_HOST, port=config.IMAP_PORT,
                   security=config.IMAP_SECURITY, user=config.IMAP_USER,
                   password=config.IMAP_PASSWORD, mailbox=config.IMAP_MAILBOX)

    def configured(self) -> bool:
        return bool(self.host and self.user)


def _resolve(settings: "ImapSettings | None") -> "ImapSettings":
    return settings if settings is not None else ImapSettings.from_config()


def is_configured() -> bool:
    """True when enough env IMAP settings exist to read the main mailbox.
    Per-member mailboxes carry their own settings."""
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


def _is_auto_reply_headers(get_header) -> bool:
    auto = str(get_header("Auto-Submitted") or "").strip().lower()
    if auto.startswith("auto-replied") or auto.startswith("auto-generated"):
        return True
    if get_header("X-Autoreply") or get_header("X-Autorespond"):
        return True
    return str(get_header("Precedence") or "").strip().lower() in (
        "auto_reply", "bulk", "junk")


def _is_auto_reply(msg) -> bool:
    return _is_auto_reply_headers(msg.get)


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


def _message_owned(conn, message_id: int, owner: str | None) -> bool:
    if owner is None:
        return models.get_message(conn, message_id) is not None
    row = conn.execute(
        "SELECT c.owner_email FROM messages m "
        "JOIN campaigns c ON c.id=m.campaign_id WHERE m.id=?",
        (message_id,)).fetchone()
    return row is not None and \
        (row["owner_email"] or "").strip().lower() == owner.strip().lower()


def _message_exists(conn, message_id: int) -> bool:
    return conn.execute("SELECT 1 FROM messages WHERE id=?",
                        (int(message_id),)).fetchone() is not None


def _match_reply(conn, msg, raw, owner: str | None = None):
    """Return (message_id, detail) for a reply, matching to the EXACT outbound
    message. Prefer the Message-ID our send embedded, quoted back in
    In-Reply-To / References. Fall back to an address match only when it is
    unambiguous (the contact is in a single sequence); two or more sequences
    to the same person is left for review. When `owner` is given only that
    mailbox owner's campaigns are considered."""
    ids = msgid.extract(msg.get("In-Reply-To"), msg.get("References"))
    if owner is None:
        for mid in ids:
            if _message_owned(conn, mid, None):
                return mid, "matched In-Reply-To/References"
    else:
        foreign = False
        for mid in ids:
            if _message_owned(conn, mid, owner):
                return mid, "matched In-Reply-To/References"
            if _message_exists(conn, mid):
                foreign = True
        if foreign:
            # A quoted Message-ID that belongs to another workspace must not
            # fall through to an address-only match here.
            return None, "reply quotes another workspace's message"
    sender = parseaddr(str(msg.get("From", "")))[1].lower()
    cands = models.outbound_candidates(conn, sender, owner=owner) if sender else {}
    if len(cands) == 1:
        return next(iter(cands.values())), "matched sole outbound to sender"
    if len(cands) > 1:
        return None, "reply matches multiple sequences to this address"
    return None, "no matching outbound"


def _match_bounce(conn, msg, raw, owner: str | None = None):
    """Return (message_id, recipient, detail) for a bounce. Prefer the
    original Message-ID embedded in the returned headers; fall back to the
    DSN's Final-Recipient address."""
    text = raw.decode("utf-8", "replace")
    ids = msgid.extract(text)  # scans the embedded original headers
    mid = None
    if owner is None:
        mid = next((i for i in ids if _message_owned(conn, i, None)), None)
    else:
        foreign = False
        for i in ids:
            if _message_owned(conn, i, owner):
                mid = i
                break
            if _message_exists(conn, i):
                foreign = True
        if mid is None and foreign:
            return None, None, "bounce quotes another workspace's message"
    _, _, final = _parse_dsn(msg)
    recip = parseaddr(final or "")[1].lower() or None
    if recip is None and mid is not None:
        om = conn.execute("SELECT approved_recipient FROM messages WHERE id=?",
                          (mid,)).fetchone()
        recip = (om["approved_recipient"] or "").lower() or None if om else None
    if mid is not None:
        return mid, recip, "matched original Message-ID"
    if recip and models.sent_message_to(conn, recip, owner=owner) is not None:
        return None, recip, "matched Final-Recipient address"
    return None, recip, "no matching outbound"


def process_raw(conn, raw, owner: str | None = None) -> dict:
    """Process one inbound email given as raw bytes. Idempotent by uid, and
    tied to the EXACT outbound message where possible. `owner` is the mailbox
    owner for member mailboxes (None for the env mailbox)."""
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    msg = message_from_bytes(raw, policy=_default_policy)
    uid = str(msg.get("Message-ID", "")).strip() or \
        ("sha256:" + hashlib.sha256(raw).hexdigest())

    c = classify(msg)
    kind, recipient, detail = c["kind"], c["recipient"], c["detail"]
    matched = None

    if kind == "reply":
        matched, detail = _match_reply(conn, msg, raw, owner=owner)
        if matched is None:
            kind = "ambiguous"  # unmatched or more than one candidate sequence
    elif kind == "bounce":
        matched, recipient, detail = _match_bounce(conn, msg, raw, owner=owner)
        if matched is None and (recipient is None or
                                models.sent_message_to(conn, recipient,
                                                       owner=owner) is None):
            kind = "ambiguous"

    if kind == "reply":
        from . import replies
        mrow = conn.execute("SELECT * FROM messages WHERE id=?",
                            (matched,)).fetchone()
        if mrow is not None:
            mdict = dict(mrow)
            camp = conn.execute(
                "SELECT owner_email FROM campaigns WHERE id=?",
                (mdict["campaign_id"],)).fetchone()
            owner_email = camp["owner_email"] if camp is not None else owner
            fields = replies.email_message_fields(msg)
            stored = replies.record_imap_reply(
                conn, uid=uid, msg=mdict, owner_email=owner_email,
                fields=fields, detail=detail)
            if not stored.get("newly"):
                return {"uid": uid, "status": "duplicate"}
            res = stored.get("stop") or {}
            return {"uid": uid, "status": "processed", "kind": "reply",
                    "message_id": matched,
                    "campaign_id": res.get("campaign_id", mdict["campaign_id"]),
                    "stopped": res.get("stopped", 0), "detail": detail}
        kind = "ambiguous"

    action = _ACTION[kind]

    # Idempotency gate: record first. A duplicate uid stops here, so no email
    # is ever acted on twice.
    newly = models.register_inbound(conn, uid, kind, recipient=recipient,
                                    matched_message_id=matched, action=action,
                                    detail=detail)
    if not newly:
        return {"uid": uid, "status": "duplicate"}

    if kind == "bounce":
        models.record_delivery_event(conn, recipient, "hard_bounce",
                                     note="imap bounce notice")
        return {"uid": uid, "status": "processed", "kind": "bounce",
                "recipient": recipient, "message_id": matched, "detail": detail}
    return {"uid": uid, "status": "review", "kind": "ambiguous",
            "recipient": recipient, "detail": detail}


def run_once(conn, messages=None, settings: "ImapSettings | None" = None,
             owner: str | None = None) -> dict:
    """Process a batch of inbound emails. `messages` is an iterable of raw
    bytes; when omitted, messages are pulled over IMAP (requires config).
    `settings` selects the mailbox (env main mailbox by default, or a member
    mailbox). Returns a summary with per-message results."""
    if messages is None:
        messages = _imap_pull(settings, seen=models.seen_inbound(conn))
    results = []
    for raw in messages:
        try:
            results.append(process_raw(conn, raw, owner=owner))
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

def _imap_connect(st: "ImapSettings"):
    """Open an IMAP connection honoring the identity's transport security."""
    import imaplib
    if st.security == "ssl":
        return imaplib.IMAP4_SSL(st.host, st.port, timeout=_IMAP_TIMEOUT)
    M = imaplib.IMAP4(st.host, st.port, timeout=_IMAP_TIMEOUT)
    if st.security != "none":
        M.starttls()
    return M


def verify_imap(settings: "ImapSettings | None" = None) -> None:
    """Authorized IMAP readiness probe: connect, log in and open the mailbox
    READ-ONLY — touching nothing. Raises InboxError on any failure. Call it
    only when the user has explicitly authorized a connection check."""
    import imaplib
    st = _resolve(settings)
    if not st.configured():
        raise InboxError("IMAP is not configured")
    M = None
    try:
        M = _imap_connect(st)
        M.login(st.user, st.password)
        typ, _ = M.select(st.mailbox, readonly=True)
        if typ != "OK":
            raise InboxError(f"could not open mailbox {st.mailbox!r}")
    except imaplib.IMAP4.error as e:
        raise InboxError(f"IMAP login failed: {e}") from e
    except OSError as e:
        raise InboxError(f"IMAP connection failed: {e}") from e
    finally:
        if M is not None:
            try:
                M.logout()
            except Exception:
                pass


_IMAP_TIMEOUT = 20      # seconds; an unresponsive server must not hang the worker
_LOOKBACK_DAYS = 14
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
           "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _imap_pull(settings: "ImapSettings | None" = None, limit: int = 100,
               seen: "set[str] | frozenset" = frozenset()):
    """Fetch recent messages not processed before, as raw bytes, newest first.

    What is new is decided by our own record of processed Message-IDs
    (``seen``), not the mailbox's unread flag: a reply its owner opened before
    we looked is still a reply, and must still stop the follow-ups. Everything
    is read with PEEK, so the owner's unread mail stays unread."""
    st = _resolve(settings)
    if not st.configured():
        raise InboxError("IMAP is not configured")
    M = _imap_connect(st)
    try:
        M.login(st.user, st.password)
        typ, _ = M.select(st.mailbox, readonly=True)
        if typ != "OK":
            raise InboxError(f"could not open mailbox {st.mailbox!r}")
        day = date.today() - timedelta(days=_LOOKBACK_DAYS)
        typ, data = M.search(None, "SINCE",
                             f"{day.day:02d}-{_MONTHS[day.month - 1]}-{day.year}")
        ids = (data[0].split() if data and data[0] else [])[-1000:]
        fresh = []
        for start in range(0, len(ids), 200):
            part = ids[start:start + 200]
            typ, heads = M.fetch(b",".join(part).decode("ascii"),
                                 "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])")
            known = set()
            for item in heads or []:
                if isinstance(item, tuple):
                    mid = message_from_bytes(item[1], policy=_default_policy)
                    if str(mid.get("Message-ID", "")).strip() in seen:
                        known.add(item[0].split()[0])
            fresh += [i for i in part if i not in known]
        out = []
        for i in reversed(fresh[-limit:]):
            typ, md = M.fetch(i.decode("ascii"), "(BODY.PEEK[])")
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
