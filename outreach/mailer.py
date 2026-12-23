"""Real email sending over SMTP — Python standard library only.

This is the one place the app actually puts mail on the wire. It is used by
the dispatch pass (models.run_send_simulation) ONLY when live sending is both
configured and explicitly enabled (see config.SEND_LIVE / is_live). Otherwise
dispatch stays a labeled simulation and this module is never called.

Design:
* smtplib + ssl + email.message from the stdlib — no third-party dependency,
  consistent with the rest of the app.
* Transport security: STARTTLS (default, port 587), implicit TLS/SSL
  (port 465), or an explicit insecure 'none' for a local relay in testing.
* A single send() call per message; any failure raises MailerError so the
  caller can hold the message (never mark it sent) and record the reason.
"""
from __future__ import annotations

import smtplib
import ssl
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formataddr, parseaddr

from . import config


class MailerError(RuntimeError):
    """A message could not be sent. The dispatch pass treats this as 'held'
    (the message is NOT marked sent) and records the reason.

    ``unconfirmed`` means the mail server had been handed the email but its
    answer never came, so it may have gone out. It must not be resent
    automatically."""

    def __init__(self, message: str, unconfirmed: bool = False):
        super().__init__(message)
        self.unconfirmed = unconfirmed


# Stored as the message's send_error; models tells these apart by this text.
UNCONFIRMED = ("The connection dropped before your mail service confirmed this email, so it may "
               "have been sent. Check your Sent folder or mail service’s activity log.")


@dataclass(frozen=True)
class SmtpSettings:
    """One SMTP sending identity. The env-configured "main mailbox" and each
    per-member connected mailbox are both expressed as this, so the transport
    code below never needs to know which it is."""
    host: str
    port: int = 587
    security: str = "starttls"      # starttls | ssl | none
    user: str = ""
    password: str = ""
    from_email: str = ""
    from_name: str = ""
    timeout: int = 30

    @classmethod
    def from_config(cls) -> "SmtpSettings":
        return cls(
            host=config.SMTP_HOST, port=config.SMTP_PORT,
            security=config.SMTP_SECURITY, user=config.SMTP_USER,
            password=config.SMTP_PASSWORD, from_email=config.SMTP_FROM,
            from_name=config.SMTP_FROM_NAME, timeout=config.SMTP_TIMEOUT)

    def configured(self) -> bool:
        return bool(self.host and self.from_email)


def _resolve(settings: "SmtpSettings | None") -> "SmtpSettings":
    return settings if settings is not None else SmtpSettings.from_config()


def is_configured() -> bool:
    """True when enough env SMTP settings exist to attempt a real send with the
    main (deployment-level) mailbox. Per-member mailboxes carry their own
    settings and do not depend on this."""
    return bool(config.SMTP_HOST and config.SMTP_FROM)


def is_live() -> bool:
    """True only when real sending is configured AND explicitly switched on.
    When this is False the app sends nothing externally."""
    return bool(config.SEND_LIVE and is_configured())


def _build(to_email: str, subject: str, body: str,
           from_email: str | None, from_name: str | None,
           message_id: int | None = None,
           settings: "SmtpSettings | None" = None) -> EmailMessage:
    st = _resolve(settings)
    # Envelope/header From defaults to the authenticated mailbox; a campaign
    # may override the display address, but note many providers reject a From
    # that is not the authenticated identity.
    sender = (from_email or "").strip() or st.from_email
    display = (from_name or st.from_name or "").strip()
    to_addr = parseaddr(to_email)[1]
    if "@" not in (to_addr or ""):
        raise MailerError(f"invalid recipient address: {to_email!r}")
    msg = EmailMessage()
    msg["To"] = to_addr
    msg["From"] = formataddr((display, sender)) if display else sender
    msg["Subject"] = subject or ""
    # A self-verifying Message-ID so replies/bounces correlate to THIS exact
    # outbound message (not just the recipient address). See outreach/msgid.py.
    if message_id is not None:
        from . import msgid as _msgid
        msg["Message-ID"] = _msgid.make(message_id)
    msg.set_content(body or "")
    return msg


def send(to_email: str, subject: str, body: str,
         from_email: str | None = None, from_name: str | None = None,
         message_id: int | None = None,
         settings: "SmtpSettings | None" = None) -> None:
    """Send one message now. Raises MailerError on any failure.

    `settings` picks the sending identity: omit it for the env main mailbox,
    or pass a per-member SmtpSettings. The caller is responsible for all policy
    (approval evidence, recipient binding, suppression, daily limits, quiet
    hours) — this function only transmits what it is given.
    """
    st = _resolve(settings)
    if not st.configured():
        raise MailerError("SMTP is not configured")
    msg = _build(to_email, subject, body, from_email, from_name, message_id, st)
    s = None
    try:
        s = _connect(st)
        if st.user:
            s.login(st.user, st.password)
        s.send_message(msg)
    except (smtplib.SMTPException, ssl.SSLError, OSError) as e:
        raise MailerError(f"SMTP send failed: {e}",
                          unconfirmed=getattr(s, "awaiting_receipt", False)) from e
    finally:
        # The email's fate is settled; a failed goodbye must not change it.
        if s is not None:
            try:
                s.quit()
            except (smtplib.SMTPException, OSError):
                s.close()


def verify_connection(settings: "SmtpSettings | None" = None) -> None:
    """Authorized SMTP readiness probe: connect, negotiate TLS and log in —
    WITHOUT sending any message. Raises MailerError on any failure.

    It ends with a NOOP and disconnects, transmitting no email. Call it only
    when the user has explicitly authorized a connection check. `settings`
    selects the identity (env main mailbox by default, or a member mailbox).
    """
    st = _resolve(settings)
    if not st.configured():
        raise MailerError("SMTP is not configured")
    try:
        with _connect(st) as s:
            if st.user:
                s.login(st.user, st.password)
            s.noop()
    except (smtplib.SMTPException, ssl.SSLError, OSError) as e:
        raise MailerError(f"SMTP connect/login failed: {e}") from e


class _TracksReceipt:
    """Knows whether the server is still to answer for an email's content:
    354 means "send it", and the next reply says if it was accepted."""
    awaiting_receipt = False

    def getreply(self):
        reply = super().getreply()
        self.awaiting_receipt = reply[0] == 354
        return reply


class _SMTP(_TracksReceipt, smtplib.SMTP):
    pass


class _SMTP_SSL(_TracksReceipt, smtplib.SMTP_SSL):
    pass


def _connect(st: "SmtpSettings"):
    """Open an SMTP connection honoring the identity's transport security.
    Returns a context-manager SMTP object (not yet authenticated)."""
    if st.security == "ssl":
        ctx = ssl.create_default_context()
        return _SMTP_SSL(st.host, st.port, timeout=st.timeout, context=ctx)
    s = _SMTP(st.host, st.port, timeout=st.timeout)
    s.ehlo()
    if st.security != "none":
        s.starttls(context=ssl.create_default_context())
        s.ehlo()
    return s


def explain(error) -> tuple[str, bool]:
    """(what went wrong in plain words, whether retrying is pointless) for a
    failed send. The raw error stays in the event log only."""
    if getattr(error, "unconfirmed", False):
        return UNCONFIRMED, True
    cause = error.__cause__ or error
    raw = str(error)
    low = raw.lower()
    if isinstance(cause, smtplib.SMTPRecipientsRefused):
        codes = [c for c, _ in cause.recipients.values()]
        if codes and all(c >= 500 for c in codes):
            return ("The recipient’s mail server refused this address. Check that it’s correct.", True)
        return "The recipient’s mail server is refusing mail for now.", False
    if "invalid recipient" in low:
        return "This email address isn’t valid. Correct it on the contact.", True
    if isinstance(cause, smtplib.SMTPAuthenticationError) or any(
            w in low for w in ("authentication", "api key", "unauthorized", "username and password")):
        return "Your mail account refused the sign-in. Update its password or key, then retry.", False
    if isinstance(cause, smtplib.SMTPSenderRefused) or "not verified" in low \
            or "sender signature" in low:
        return "Your mail service won’t send from this From address. Verify the domain or pick another sender.", False
    if any(w in low for w in ("rate limit", "too many", "quota", "limit exceeded")):
        return "Your mail service’s sending limit was reached.", False
    if isinstance(cause, OSError) and not isinstance(cause, smtplib.SMTPException) \
            or "could not reach" in low or "timed out" in low:
        return "Couldn’t reach your mail service.", False
    return "Your mail service refused this email.", False
