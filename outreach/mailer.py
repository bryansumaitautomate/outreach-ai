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
from email.message import EmailMessage
from email.utils import formataddr, parseaddr

from . import config


class MailerError(RuntimeError):
    """A message could not be sent. The dispatch pass treats this as 'held'
    (the message is NOT marked sent) and records the reason."""


def is_configured() -> bool:
    """True when enough SMTP settings exist to attempt a real send."""
    return bool(config.SMTP_HOST and config.SMTP_FROM)


def is_live() -> bool:
    """True only when real sending is configured AND explicitly switched on.
    When this is False the app sends nothing externally."""
    return bool(config.SEND_LIVE and is_configured())


def _build(to_email: str, subject: str, body: str,
           from_email: str | None, from_name: str | None,
           message_id: int | None = None) -> EmailMessage:
    # Envelope/header From defaults to the authenticated mailbox; a campaign
    # may override the display address, but note many providers reject a From
    # that is not the authenticated identity.
    sender = (from_email or "").strip() or config.SMTP_FROM
    display = (from_name or config.SMTP_FROM_NAME or "").strip()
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
         message_id: int | None = None) -> None:
    """Send one message now. Raises MailerError on any failure.

    The caller is responsible for all policy (approval evidence, recipient
    binding, suppression, daily limits, quiet hours) — this function only
    transmits what it is given.
    """
    if not is_configured():
        raise MailerError("SMTP is not configured")
    msg = _build(to_email, subject, body, from_email, from_name, message_id)
    host, port = config.SMTP_HOST, config.SMTP_PORT
    security = config.SMTP_SECURITY
    timeout = config.SMTP_TIMEOUT
    try:
        if security == "ssl":
            ctx = ssl.create_default_context()
            with smtplib.SMTP_SSL(host, port, timeout=timeout, context=ctx) as s:
                _auth_send(s, msg)
        else:
            with smtplib.SMTP(host, port, timeout=timeout) as s:
                s.ehlo()
                if security != "none":
                    s.starttls(context=ssl.create_default_context())
                    s.ehlo()
                _auth_send(s, msg)
    except (smtplib.SMTPException, ssl.SSLError, OSError) as e:
        raise MailerError(f"SMTP send failed: {e}") from e


def _auth_send(s: smtplib.SMTP, msg: EmailMessage) -> None:
    if config.SMTP_USER:
        s.login(config.SMTP_USER, config.SMTP_PASSWORD)
    s.send_message(msg)


def verify_connection() -> None:
    """Authorized live SMTP readiness probe: connect, negotiate TLS and log in
    — WITHOUT sending any message. Raises MailerError on any failure.

    This is the only live network action in a readiness check, and it still
    transmits no email: it ends with a NOOP and disconnects. Call it only when
    the user has explicitly authorized a connection check.
    """
    if not is_configured():
        raise MailerError("SMTP is not configured")
    host, port = config.SMTP_HOST, config.SMTP_PORT
    security = config.SMTP_SECURITY
    timeout = config.SMTP_TIMEOUT
    try:
        if security == "ssl":
            ctx = ssl.create_default_context()
            with smtplib.SMTP_SSL(host, port, timeout=timeout, context=ctx) as s:
                _auth_only(s)
        else:
            with smtplib.SMTP(host, port, timeout=timeout) as s:
                s.ehlo()
                if security != "none":
                    s.starttls(context=ssl.create_default_context())
                    s.ehlo()
                _auth_only(s)
    except (smtplib.SMTPException, ssl.SSLError, OSError) as e:
        raise MailerError(f"SMTP connect/login failed: {e}") from e


def _auth_only(s: smtplib.SMTP) -> None:
    if config.SMTP_USER:
        s.login(config.SMTP_USER, config.SMTP_PASSWORD)
    s.noop()
