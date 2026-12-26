"""Replies: receive them through Resend's receiving API (polled, no webhook)
or a member's IMAP mailbox, store them, stop follow-ups, and optionally
email a copy to the member.

A reply address is signed for one outbound message: ``r-<id>-<sig>@reply.<domain>``.
Only mail addressed to a signed address we issued is fetched and stored.
A stored human reply and the stop of its campaign's unsent follow-ups commit
in one transaction with the inbound ledger entry.
"""
from __future__ import annotations

import json
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr, parsedate_to_datetime

from . import config, db as dbmod, models, msgid, providers, secrets, verify

LOOKBACK_DAYS = 14
MAX_PAGES = 5
MAX_NEW = 50
BODY_LIMIT = 20000
CHECK_BUDGET = 25          # seconds for one check pass across all sources
MAX_FORWARD_ATTEMPTS = 3
MAX_FORWARD = 25           # copies per forward pass
FORWARD_BUDGET = 25        # seconds for one forward pass
UNREADABLE_BODY = "This reply couldn't be read. Open it in Resend."

_REPLY_TEXTS = {
    "auth": "Resend refused the key. Use a key with Full access.",
    "rate": "Resend is rate-limiting checks. It will try again shortly.",
    "network": "Could not reach Resend to check for replies. It will try again shortly.",
    "too_many": "Too many new replies to import at once. The rest will be picked up next time.",
    "pages": "Too many reply pages to read at once. The rest will be picked up next time.",
    "deadline": "Checking for replies took too long. It will try again shortly.",
    "unreadable": "One email could not be read from Resend. It will try again next time.",
    "generic": "Could not check replies right now. It will try again shortly.",
    "no_creds": "Resend is not connected for this domain. Turn on replies again.",
    "forward_no_domain": "No connected provider domain can send this copy.",
    "forward_generic": "Could not email this reply copy. It will try again shortly.",
    "rate_now": "Resend is rate-limiting requests. Try again in a minute.",
    "network_now": "Could not reach Resend. Try again in a minute.",
    "server_now": "Resend is having trouble right now. Try again in a minute.",
    "connect_generic": "Resend could not set up replies. Try again in a minute.",
    "invalid_forward": "Enter one valid email address.",
}


class ReplyError(ValueError):
    """A reply setting/check error with a safe message for the member."""


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def _now_iso() -> str:
    return models._now_iso()


def _owner_key(value) -> str:
    return (str(value or "")).strip().lower()


def _as_list(value) -> list:
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, (list, tuple, set, frozenset)):
        return list(value)
    return [value]


def _collect_addresses(*values) -> list[str]:
    out: list[str] = []
    for value in values:
        for item in _as_list(value):
            if isinstance(item, dict):
                item = (item.get("email") or item.get("address")
                        or item.get("value") or "")
            if isinstance(item, str) and item.strip():
                out.append(item.strip())
    return out


def _split_address(raw) -> tuple[str, str]:
    """Split an incoming display-name/address string into (name, lowercase
    address), tolerating odd display names and never raising."""
    if not isinstance(raw, str):
        return "", ""
    try:
        chars = []
        for ch in raw:
            try:
                cat = unicodedata.category(ch)
            except Exception:
                cat = ""
            if ch in "\r\n\t" or cat.startswith("C"):
                chars.append(" ")
            else:
                chars.append(ch)
        text = " ".join("".join(chars).split())
        if not text:
            return "", ""

        def valid(addr: str) -> bool:
            a = (addr or "").strip()
            if not a or any(ch.isspace() for ch in a):
                return False
            if any(ch in a for ch in "<>,\"'"):
                return False
            if a.count("@") != 1:
                return False
            local, dom = a.split("@", 1)
            return bool(local and dom)

        def clean_name(value: str) -> str:
            n = (value or "").strip()
            if len(n) >= 2 and n[0] == '"' and n[-1] == '"':
                n = n[1:-1].strip()
            return n

        name, addr = parseaddr(text)
        name = clean_name(name)
        if valid(addr):
            return name, addr.strip().lower()
        name_candidate = name
        if text.endswith(">"):
            idx = text.rfind("<")
            if idx != -1:
                cand = text[idx + 1:-1].strip()
                before = clean_name(text[:idx])
                if before:
                    name_candidate = before
                if valid(cand):
                    return before, cand.lower()
        if valid(text):
            return "", text.lower()
        return name_candidate, ""
    except Exception:
        return "", ""


def _clean_body(text) -> str:
    if not isinstance(text, str):
        return ""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    out = []
    for ch in text:
        if ch in "\n\t":
            out.append(ch)
        elif unicodedata.category(ch).startswith("C"):
            continue
        else:
            out.append(ch)
    return "".join(out)[:BODY_LIMIT]


def _plain_body(text, html) -> str:
    if isinstance(text, str) and text.strip():
        return _clean_body(text)
    if isinstance(html, str) and html.strip():
        try:
            from . import filetext
            return _clean_body(filetext._html_text(html))
        except Exception:
            pass
    if isinstance(text, str):
        return _clean_body(text)
    return ""


def _clean_single_line(value) -> str:
    if value is None:
        return ""
    text = str(value)
    out = []
    for ch in text:
        if ch in "\t\r\n":
            out.append(" ")
        elif unicodedata.category(ch).startswith("C"):
            continue
        else:
            out.append(ch)
    return " ".join("".join(out).split())


def _clean_display_name(value) -> str:
    return _clean_single_line(value)


def _headers_map(raw) -> dict:
    out: dict = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            out[str(k).strip().lower()] = v
    elif isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                name = item.get("name") or item.get("Name")
                val = item.get("value") or item.get("Value")
                if name:
                    out[str(name).strip().lower()] = val
    return out


def _hget(headers: dict, name: str) -> str:
    v = headers.get(name.strip().lower())
    if isinstance(v, (list, tuple)):
        v = v[0] if v else ""
    if v is None:
        return ""
    return str(v).strip()


def _is_auto_reply(headers: dict, from_email: str) -> bool:
    # Reuse the IMAP reader's auto-reply header rules, plus the broader
    # Auto-Submitted rule: anything except "no" is automated.
    auto = _hget(headers, "Auto-Submitted").lower()
    if auto and auto != "no":
        return True
    from . import inbox
    if inbox._is_auto_reply_headers(lambda name: _hget(headers, name)):
        return True
    sender = (from_email or "").strip().lower()
    return any(d in sender
               for d in ("mailer-daemon", "postmaster", "mail-daemon"))


def _attachment_names(detail: dict) -> list[str]:
    out = []
    for a in _as_list((detail or {}).get("attachments")):
        name = None
        if isinstance(a, dict):
            name = a.get("filename") or a.get("name") or a.get("fileName")
        elif isinstance(a, str):
            name = a
        name = _clean_single_line(name)
        if name:
            out.append(name)
    return out


def _parse_ts(value) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _ts_sort(value) -> float:
    dt = _parse_ts(value)
    return dt.timestamp() if dt else 0.0


def _from_parts(detail: dict) -> tuple[str, str | None]:
    raw = detail.get("from")
    if isinstance(raw, list):
        raw = raw[0] if raw else ""
    name = ""
    email = ""
    if isinstance(raw, dict):
        name = str(raw.get("name") or "")
        raw_email = raw.get("email") or raw.get("address") or ""
        split_name, email = _split_address(
            str(raw_email) if raw_email is not None else "")
        if not name.strip() and split_name:
            name = split_name
    elif isinstance(raw, str):
        name, email = _split_address(raw)
    return email.strip().lower(), (_clean_display_name(name) or None)


def _first_address(raw) -> str | None:
    for item in _collect_addresses(raw):
        _, addr = _split_address(item)
        if addr:
            return addr
    return None


def _subject(value) -> str:
    if value is None:
        return ""
    return str(value).replace("\r", " ").replace("\n", " ").strip()


def _parse_resend_reply(detail: dict, item: dict | None = None) -> dict:
    item = item if isinstance(item, dict) else {}
    hmap = _headers_map(detail.get("headers"))
    from_email, from_name = _from_parts(detail) if detail.get("from") is not None \
        else _from_parts(item)
    if not from_email:
        hname, haddr = _split_address(_hget(hmap, "From"))
        if haddr:
            from_email = haddr
            if not from_name and hname:
                from_name = _clean_display_name(hname) or None
    subject = detail.get("subject")
    if subject is None:
        subject = item.get("subject")
    if subject is None:
        subject = _hget(hmap, "Subject")
    reply_to = detail.get("reply_to")
    if not reply_to:
        reply_to = item.get("reply_to")
    if not reply_to:
        reply_to = _hget(hmap, "Reply-To")
    received_at = (detail.get("created_at") or item.get("created_at")
                   or _now_iso())
    attachments = _attachment_names(detail) or _attachment_names(item)
    return {
        "from_email": from_email,
        "from_name": from_name,
        "reply_to": _first_address(reply_to),
        "subject": _subject(subject),
        "body": _plain_body(detail.get("text"), detail.get("html")),
        "attachments": attachments,
        "received_at": str(received_at),
    }


def _message_row(conn, message_id: int) -> dict | None:
    row = conn.execute("SELECT * FROM messages WHERE id=?",
                       (int(message_id),)).fetchone()
    return dict(row) if row is not None else None


def _message_meta(conn, message_id: int) -> dict | None:
    row = conn.execute(
        "SELECT m.id, m.campaign_id, m.contact_id, c.owner_email "
        "FROM messages m JOIN campaigns c ON c.id=m.campaign_id "
        "WHERE m.id=?", (int(message_id),)).fetchone()
    return dict(row) if row is not None else None


def _raw_error(e, creds: dict | None = None) -> str:
    text = str(e)
    for v in (creds or {}).values():
        if isinstance(v, str) and len(v) >= 4:
            text = text.replace(v, "***")
    return text[:300]


def _log_check_error(conn, entity: str, summary: str, error, creds=None) -> None:
    try:
        models.log_event(conn, "reply_check_error", summary, entity=entity,
                         meta={"error": _raw_error(error, creds)})
    except Exception:
        pass


def _plain_provider_error(e, action: str = "",
                          creds: dict | None = None) -> str:
    status = getattr(e, "status", None)
    name = str(getattr(e, "name", None) or "").strip().lower()
    msg_raw = str(e or "")
    msg = msg_raw.lower()
    key_names = {"restricted_api_key", "invalid_api_key", "missing_api_key",
                 "invalid_key", "restricted_key"}
    is_key = status == 401 or name in key_names or msg.strip() in key_names
    if is_key:
        return _REPLY_TEXTS["auth"]

    if action in ("connect", "refresh"):
        if status == 429:
            return _REPLY_TEXTS["rate_now"]
        network = (status is None and not msg_raw.strip()) or \
            any(x in msg for x in ("could not reach", "timed out", "timeout",
                                   "connection", "network"))
        if network:
            return _REPLY_TEXTS["network_now"]
        if status is not None and status >= 500:
            return _REPLY_TEXTS["server_now"]
        if status is not None and 400 <= status < 500:
            safe = msg_raw.strip()
            for v in (creds or {}).values():
                if isinstance(v, str) and len(v) >= 4:
                    safe = safe.replace(v, "***")
            return safe or _REPLY_TEXTS["connect_generic"]
        return _REPLY_TEXTS["connect_generic"]

    if status == 429:
        return _REPLY_TEXTS["rate"]
    if status == 403:
        return _REPLY_TEXTS["auth"]
    if any(x in msg for x in ("could not reach", "timed out", "timeout")):
        return _REPLY_TEXTS["network"]
    if status:
        return f"Resend could not check for replies (HTTP {status}). It will try again shortly."
    return _REPLY_TEXTS["generic"]


def _domain_creds(conn, row) -> dict:
    d = dict(row)
    raw = ""
    try:
        raw = secrets.get(conn, d.get("provider_secret_ref") or "")
    except Exception:
        raw = ""
    if not raw:
        raise ReplyError(_REPLY_TEXTS["no_creds"])
    try:
        creds = json.loads(raw)
    except ValueError:
        raise ReplyError("The saved Resend key could not be read. Connect the domain again.")
    if not isinstance(creds, dict) or not creds.get("api_key"):
        raise ReplyError("The saved Resend key is missing. Connect the domain again.")
    return creds


def _validate_forward(forward_to, reply_domain: str | None) -> str:
    invalid = _REPLY_TEXTS["invalid_forward"]
    if forward_to is None:
        fwd = ""
    elif isinstance(forward_to, str):
        fwd = forward_to.strip()
    else:
        raise ReplyError(invalid)
    if not fwd:
        return ""
    if "," in fwd or ";" in fwd:
        raise ReplyError(invalid)
    _, addr = parseaddr(fwd)
    if not addr or addr.strip().lower() != fwd.lower():
        raise ReplyError(invalid)
    if verify.classify(fwd).status == "invalid":
        raise ReplyError(invalid)
    dom = fwd.rpartition("@")[2].strip().lower()
    if reply_domain and dom == reply_domain.strip().lower():
        raise ReplyError("Enter one valid email address not at the reply domain.")
    return fwd


def _domain_reply_name(row) -> str:
    domain = str(dict(row).get("domain") or "").strip().lower()
    return ("reply." + domain) if domain else ""


# --------------------------------------------------------------------------
# Reply domain settings
# --------------------------------------------------------------------------

def enable(conn, domain_row, forward_to: str | None = "") -> dict:
    row = dict(domain_row)
    if (row.get("provider") or "").lower() != "resend":
        raise ReplyError("Replies need a domain connected to Resend.")
    if (row.get("provider_status") or "").lower() != "verified":
        raise ReplyError("Verify this domain with Resend before turning on replies.")
    base = str(row.get("domain") or "").strip().lower()
    if not base:
        raise ReplyError("This domain has no name.")
    reply_domain = "reply." + base
    fwd = _validate_forward(forward_to, reply_domain)
    creds = _domain_creds(conn, row)
    try:
        res = providers.resend_reply_connect(
            creds, reply_domain, region=row.get("provider_region"))
    except providers.ProviderError as e:
        raise ReplyError(_plain_provider_error(e, "connect", creds))
    status = res.get("status") or "pending"
    records = res.get("records") or []
    conn.execute(
        "UPDATE sending_domains SET reply_domain=?, reply_remote_id=?, "
        "reply_status=?, reply_records=?, reply_forward_to=?, "
        "reply_checked_at=NULL, reply_error=NULL WHERE id=?",
        (reply_domain, res.get("remote_id"), status,
         json.dumps(records, ensure_ascii=False), fwd,
         row.get("id")))
    dbmod.safe_commit(conn)
    models.log_event(
        conn, "domain_replies_enabled",
        f"Replies turned on for {row.get('domain')}",
        entity=f"domain:{row.get('id')}",
        meta={"status": status})
    return {"domain": reply_domain, "status": status,
            "records": records, "forward_to": fwd}


def refresh(conn, domain_row) -> dict:
    row = dict(domain_row)
    if (row.get("provider") or "").lower() != "resend":
        raise ReplyError("Replies need a domain connected to Resend.")
    remote_id = row.get("reply_remote_id")
    if not remote_id:
        raise ReplyError("Turn on replies for this domain first.")
    creds = _domain_creds(conn, row)
    try:
        res = providers.resend_reply_refresh(creds, str(remote_id))
    except providers.ProviderError as e:
        raise ReplyError(_plain_provider_error(e, "refresh", creds))
    status = res.get("status") or "pending"
    records = res.get("records") or []
    conn.execute(
        "UPDATE sending_domains SET reply_status=?, reply_records=? WHERE id=?",
        (status, json.dumps(records, ensure_ascii=False), row.get("id")))
    dbmod.safe_commit(conn)
    return {"status": status, "records": records}


def set_forward(conn, domain_row, forward_to: str) -> dict:
    row = dict(domain_row)
    reply_domain = row.get("reply_domain") or _domain_reply_name(row)
    fwd = _validate_forward(forward_to, reply_domain)
    conn.execute(
        "UPDATE sending_domains SET reply_forward_to=? WHERE id=?",
        (fwd, row.get("id")))
    dbmod.safe_commit(conn)
    return {"forward_to": fwd}


def disable(conn, domain_row) -> None:
    row = dict(domain_row)
    conn.execute(
        "UPDATE sending_domains SET reply_domain=NULL, reply_remote_id=NULL, "
        "reply_status=NULL, reply_records=NULL, reply_forward_to=NULL, "
        "reply_checked_at=NULL, reply_error=NULL WHERE id=?",
        (row.get("id"),))
    dbmod.safe_commit(conn)


# --------------------------------------------------------------------------
# Storing a reply (one atomic unit with the inbound ledger + stop)
# --------------------------------------------------------------------------

def _store_reply(conn, *, uid: str, kind: str, msg: dict, owner_email: str | None,
                 from_email: str, from_name: str | None, reply_to: str | None,
                 subject: str, body: str, attachments: list, received_at: str,
                 forward_to: str | None, detail: str,
                 inbound_kind: str | None = None,
                 action: str | None = None) -> dict:
    with dbmod.atomic(conn):
        newly = models.register_inbound(
            conn, uid, inbound_kind or kind,
            recipient=from_email or None,
            matched_message_id=msg["id"],
            action=action or ("replied_stopped" if kind == "reply"
                              else "auto_reply"),
            detail=detail)
        if not newly:
            return {"newly": False}
        conn.execute(
            "INSERT INTO replies (owner_email, uid, message_id, campaign_id, "
            "contact_id, kind, from_email, from_name, reply_to, subject, body, "
            "attachments, received_at, forward_to) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (owner_email, uid, msg.get("id"), msg.get("campaign_id"),
             msg.get("contact_id"), kind, from_email, from_name, reply_to,
             subject, body,
             json.dumps(attachments or [], ensure_ascii=False),
             received_at, forward_to))
        stop = None
        if kind == "reply":
            stop = models._stop_followups_for_message(conn, msg)
    return {"newly": True, "stop": stop}


def record_imap_reply(conn, *, uid: str, msg: dict, owner_email: str | None,
                      fields: dict, detail: str) -> dict:
    """Store one matched IMAP human reply in the same atomic unit that
    registers its uid and stops its campaign's unsent follow-ups."""
    return _store_reply(
        conn, uid=uid, kind="reply", msg=msg, owner_email=owner_email,
        from_email=fields.get("from_email") or "",
        from_name=fields.get("from_name"),
        reply_to=fields.get("reply_to"),
        subject=fields.get("subject") or "",
        body=fields.get("body") or "",
        attachments=fields.get("attachments") or [],
        received_at=fields.get("received_at") or _now_iso(),
        forward_to=None, detail=detail,
        inbound_kind="reply", action="replied_stopped")


def email_message_fields(msg) -> dict:
    """Extract the stored reply fields from an email.message.Message. Never
    raises: a strange email still falls back to its sender address."""
    raw_from = ""
    try:
        raw_from = str(msg.get("From", "") or "")
    except Exception:
        raw_from = ""
    from_name, from_email = _split_address(raw_from)
    fallback = {
        "from_email": from_email,
        "from_name": None,
        "reply_to": None,
        "subject": "",
        "body": "",
        "attachments": [],
        "received_at": _now_iso(),
    }
    try:
        _, reply_addr = _split_address(str(msg.get("Reply-To", "") or ""))
        reply_to = reply_addr or None
        subject = _subject(msg.get("Subject"))
        text_parts: list[str] = []
        html_parts: list[str] = []
        attachments: list[str] = []
        for part in msg.walk():
            if part.is_multipart():
                continue
            filename = part.get_filename()
            if filename:
                name = _clean_single_line(filename)
                if name:
                    attachments.append(name)
                continue
            disp = (part.get_content_disposition() or "").lower()
            if disp == "attachment":
                continue
            ctype = part.get_content_type()
            if ctype not in ("text/plain", "text/html"):
                continue
            try:
                raw = part.get_payload(decode=True) or b""
                charset = part.get_content_charset() or "utf-8"
                text = raw.decode(charset, "replace")
            except Exception:
                text = ""
            if ctype == "text/plain":
                text_parts.append(text)
            else:
                html_parts.append(text)
        body = _plain_body("\n".join(text_parts), "\n".join(html_parts))
        received_at = _now_iso()
        raw_date = msg.get("Date")
        if raw_date:
            try:
                dt = parsedate_to_datetime(str(raw_date))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                received_at = dt.astimezone(timezone.utc).replace(
                    microsecond=0).isoformat()
            except Exception:
                pass
        return {
            "from_email": from_email,
            "from_name": _clean_display_name(from_name) or None,
            "reply_to": (reply_to.strip().lower() if reply_to else None),
            "subject": subject,
            "body": body,
            "attachments": attachments,
            "received_at": received_at,
        }
    except Exception:
        return fallback


# --------------------------------------------------------------------------
# Checking Resend receiving
# --------------------------------------------------------------------------

def _set_domain_check_error(conn, domain_id: int, text: str,
                            old_error: str | None = None,
                            raw_error: str | None = None) -> None:
    conn.execute("UPDATE sending_domains SET reply_error=? WHERE id=?",
                 (text, domain_id))
    dbmod.safe_commit(conn)
    if text is not None and text != old_error:
        try:
            meta = {"error": text}
            if raw_error:
                meta["raw"] = raw_error
            models.log_event(conn, "reply_check_failed",
                             f"Reply check failed for domain {domain_id}",
                             entity=f"domain:{domain_id}", meta=meta)
        except Exception:
            pass


def _transient_failure(e) -> bool:
    status = getattr(e, "status", None)
    if status in (401, 403, 429):
        return True
    if status is not None and status >= 500:
        return True
    if isinstance(e, (TimeoutError, ConnectionError)):
        return True
    msg = str(e or "").lower()
    return any(x in msg for x in
               ("could not reach", "timed out", "timeout", "connection"))


def check_domain(conn, domain_row, deadline: float) -> dict:
    """Poll Resend's receiving list for one reply domain and import new mail.
    A failure records a plain reply_error; what was already processed stays."""
    row = dict(domain_row)
    domain_id = row.get("id")
    owner = row.get("owner_email")
    reply_domain = (row.get("reply_domain") or _domain_reply_name(row)).lower()
    error: str | None = None
    raw_error: str | None = None
    fetch_count = 0
    processed_replies = 0
    processed_auto = 0
    creds: dict | None = None
    started_dt = datetime.now(timezone.utc)
    started_iso = started_dt.replace(microsecond=0).isoformat()
    old_row = conn.execute(
        "SELECT reply_error, reply_checked_at FROM sending_domains WHERE id=?",
        (domain_id,)).fetchone()
    old_error = old_row["reply_error"] if old_row is not None \
        else row.get("reply_error")
    prior_checked = old_row["reply_checked_at"] if old_row is not None \
        else row.get("reply_checked_at")

    def fail(text: str) -> None:
        nonlocal error
        if error is None:
            error = text

    def note_raw(e) -> None:
        nonlocal raw_error
        if raw_error is None:
            raw_error = _raw_error(e, creds)

    def fallback_store(item: dict, msg_row: dict, owner_email: str | None,
                       uid: str) -> bool:
        nonlocal processed_replies
        try:
            fields = _parse_resend_reply({}, item)
            stored = _store_reply(
                conn, uid=uid, kind="reply", msg=msg_row,
                owner_email=owner_email,
                from_email=fields.get("from_email") or "",
                from_name=fields.get("from_name"),
                reply_to=fields.get("reply_to"),
                subject=fields.get("subject") or "",
                body=UNREADABLE_BODY,
                attachments=fields.get("attachments") or [],
                received_at=fields.get("received_at") or _now_iso(),
                forward_to=(row.get("reply_forward_to") or ""),
                detail="resend unreadable reply fallback")
        except Exception as e:
            note_raw(e)
            fail(_REPLY_TEXTS["unreadable"])
            return False
        seen.add(uid)
        if stored.get("newly"):
            processed_replies += 1
        return True

    def handle_unreadable(item: dict, msg_row: dict, owner_email: str | None,
                          uid: str, plain: str, e=None) -> None:
        if e is not None:
            note_raw(e)
        created = _parse_ts(item.get("created_at"))
        old_enough = (created is not None and
                      created <= started_dt - timedelta(hours=1))
        if old_enough:
            fallback_store(item, msg_row, owner_email, uid)
        else:
            fail(plain or _REPLY_TEXTS["unreadable"])

    if time.monotonic() < deadline:
        try:
            creds = _domain_creds(conn, row)
            seen_rows = conn.execute(
                "SELECT uid FROM inbound_events "
                "WHERE substr(uid, 1, 7)='resend:' "
                "AND datetime(created_at) >= datetime('now','-30 days')"
            ).fetchall()
            seen = {str(r[0]) for r in seen_rows}
            floor = started_dt - timedelta(days=LOOKBACK_DAYS)
            prev_checked = _parse_ts(prior_checked)
            if prev_checked is not None:
                floor = max(floor, prev_checked - timedelta(days=1))
            after = None
            pages = 0
            stop_all = False
            while not stop_all:
                if time.monotonic() >= deadline:
                    fail(_REPLY_TEXTS["deadline"])
                    break
                pages += 1
                try:
                    payload = providers.resend_received_list(creds, after=after)
                except providers.ProviderError as e:
                    note_raw(e)
                    fail(_plain_provider_error(e, "", creds))
                    break
                except Exception as e:
                    note_raw(e)
                    fail(_REPLY_TEXTS["network"])
                    break
                data = payload.get("data") if isinstance(payload, dict) else []
                if not isinstance(data, list):
                    data = []
                has_more = bool(payload.get("has_more")) \
                    if isinstance(payload, dict) else False
                if not data:
                    break
                # Newest first: a page entirely older than the floor ends paging.
                parsed_dates = [_parse_ts(it.get("created_at"))
                                if isinstance(it, dict) else None
                                for it in data]
                parsed_dates = [d for d in parsed_dates if d is not None]
                if parsed_dates and all(d < floor for d in parsed_dates):
                    break
                for item in data:
                    if not isinstance(item, dict):
                        continue
                    item_id = item.get("id")
                    if item_id is None or str(item_id).strip() == "":
                        continue
                    sid = str(item_id)
                    uid = "resend:" + sid
                    # Only mail to an address signed for one of our messages.
                    mid = msgid.from_reply_address(
                        _collect_addresses(item.get("to"), item.get("cc"),
                                           item.get("received_for")),
                        reply_domain)
                    if mid is None:
                        continue
                    meta = _message_meta(conn, mid)
                    if meta is None:
                        continue
                    if owner is not None and \
                            _owner_key(meta.get("owner_email")) != _owner_key(owner):
                        continue
                    if uid in seen:
                        continue
                    created = _parse_ts(item.get("created_at"))
                    if created is not None and created < floor:
                        continue
                    if fetch_count >= MAX_NEW:
                        fail(_REPLY_TEXTS["too_many"])
                        stop_all = True
                        break
                    if time.monotonic() >= deadline:
                        fail(_REPLY_TEXTS["deadline"])
                        stop_all = True
                        break
                    fetch_count += 1
                    list_msg_row = _message_row(conn, mid)
                    try:
                        detail = providers.resend_received_get(creds, sid)
                    except providers.ProviderError as e:
                        if _transient_failure(e):
                            note_raw(e)
                            fail(_plain_provider_error(e, "", creds))
                            if getattr(e, "status", None) in (401, 403, 429):
                                stop_all = True
                                break
                            continue
                        if list_msg_row is None:
                            continue
                        handle_unreadable(item, list_msg_row,
                                          meta.get("owner_email"), uid,
                                          _plain_provider_error(e, "", creds), e)
                        if getattr(e, "status", None) in (401, 403, 429):
                            stop_all = True
                            break
                        continue
                    except Exception as e:
                        if _transient_failure(e):
                            note_raw(e)
                            fail(_REPLY_TEXTS["network"])
                            continue
                        if list_msg_row is None:
                            continue
                        handle_unreadable(item, list_msg_row,
                                          meta.get("owner_email"), uid,
                                          _REPLY_TEXTS["unreadable"], e)
                        continue
                    if not isinstance(detail, dict) or not detail:
                        if list_msg_row is not None:
                            handle_unreadable(item, list_msg_row,
                                              meta.get("owner_email"), uid,
                                              _REPLY_TEXTS["unreadable"])
                        continue
                    detail_addrs = _collect_addresses(
                        detail.get("to"), detail.get("cc"),
                        detail.get("received_for"))
                    detail_mid = msgid.from_reply_address(detail_addrs,
                                                          reply_domain)
                    if detail_addrs and detail_mid is None:
                        # Not addressed to a signed address after all: ignore.
                        continue
                    final_mid = detail_mid if detail_mid is not None else mid
                    meta2 = _message_meta(conn, final_mid)
                    if meta2 is None or (
                            owner is not None and
                            _owner_key(meta2.get("owner_email")) != _owner_key(owner)):
                        continue
                    msg_row = _message_row(conn, final_mid)
                    if msg_row is None:
                        continue
                    try:
                        fields = _parse_resend_reply(detail, item)
                    except Exception as e:
                        handle_unreadable(item, msg_row,
                                          meta2.get("owner_email"), uid,
                                          _REPLY_TEXTS["unreadable"], e)
                        continue
                    hdrs = _headers_map(detail.get("headers"))
                    kind = "auto" if _is_auto_reply(
                        hdrs, fields.get("from_email") or "") else "reply"
                    fwd = (row.get("reply_forward_to") or "") \
                        if kind == "reply" else None
                    try:
                        stored = _store_reply(
                            conn, uid=uid, kind=kind, msg=msg_row,
                            owner_email=meta2.get("owner_email"),
                            from_email=fields.get("from_email") or "",
                            from_name=fields.get("from_name"),
                            reply_to=fields.get("reply_to"),
                            subject=fields.get("subject") or "",
                            body=fields.get("body") or "",
                            attachments=fields.get("attachments") or [],
                            received_at=fields.get("received_at") or _now_iso(),
                            forward_to=fwd,
                            detail="resend signed reply address")
                    except Exception as e:
                        handle_unreadable(item, msg_row,
                                          meta2.get("owner_email"), uid,
                                          _REPLY_TEXTS["unreadable"], e)
                        continue
                    seen.add(uid)
                    if stored.get("newly"):
                        if kind == "reply":
                            processed_replies += 1
                        else:
                            processed_auto += 1
                if stop_all:
                    break
                if not has_more:
                    break
                if pages >= MAX_PAGES:
                    if prior_checked is None:
                        # First check: older mail predates reply addresses.
                        break
                    fail(_REPLY_TEXTS["pages"])
                    break
                last = data[-1] if isinstance(data[-1], dict) else {}
                after = last.get("id")
                if after is None:
                    break
        except ReplyError as e:
            fail(str(e))
        except Exception as e:
            note_raw(e)
            fail(_REPLY_TEXTS["generic"])
    else:
        fail(_REPLY_TEXTS["deadline"])

    if error:
        _set_domain_check_error(conn, domain_id, error, old_error, raw_error)
    else:
        conn.execute(
            "UPDATE sending_domains SET reply_checked_at=?, reply_error=NULL "
            "WHERE id=?", (started_iso, domain_id))
        dbmod.safe_commit(conn)
    return {"new": processed_replies + processed_auto,
            "replies": processed_replies, "auto": processed_auto,
            "error": error, "owner": owner}


# --------------------------------------------------------------------------
# Checking all / one owner's sources (Resend domains + IMAP mailboxes)
# --------------------------------------------------------------------------

def _resend_sources(conn, owner: str | None = None) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM sending_domains WHERE " +
        models.reply_source_condition() + " ORDER BY id"
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        if owner is not None:
            row_owner = d.get("owner_email")
            if row_owner is not None and \
                    _owner_key(row_owner) != _owner_key(owner):
                continue
        out.append({
            "source": "resend", "owner": d.get("owner_email"),
            "id": int(d["id"]), "row": d,
            "checked": d.get("reply_checked_at"),
            "error": d.get("reply_error"),
        })
    return out


def _imap_sources(conn, owner: str | None = None) -> list[dict]:
    from . import mailboxes
    try:
        boxes = mailboxes.verified_imap_boxes(conn)
    except Exception:
        return []
    if not boxes:
        return []
    rows = conn.execute(
        "SELECT id, owner_email, checked_at, check_error FROM mailboxes "
        "WHERE status='active' AND imap_verified_at IS NOT NULL").fetchall()
    info = {int(r["id"]): dict(r) for r in rows}
    out = []
    for box_owner, mailbox_id in boxes:
        mid = int(mailbox_id)
        if owner is not None and _owner_key(box_owner) != _owner_key(owner):
            continue
        d = info.get(mid, {})
        out.append({
            "source": "imap", "owner": box_owner or d.get("owner_email") or "",
            "id": mid, "row": d,
            "checked": d.get("checked_at"),
            "error": d.get("check_error"),
        })
    return out


def _is_fresh(last, error, max_age: float) -> bool:
    if not max_age or max_age <= 0 or error:
        return False
    if not last:
        return False
    age = time.time() - _ts_sort(last)
    return 0 <= age < max_age


def _run_source_checks(conn, owner: str | None, max_age: float) -> tuple[dict, set]:
    from . import mailboxes
    deadline = time.monotonic() + CHECK_BUDGET
    summary = {"mailboxes": 0, "domains": 0, "new": 0, "replies": 0,
               "bounces": 0, "review": 0, "errors": 0, "error": None}
    failed: set = set()
    sources = _resend_sources(conn, owner) + _imap_sources(conn, owner)
    sources.sort(key=lambda s: (_ts_sort(s.get("checked")),
                                0 if s["source"] == "resend" else 1,
                                s["id"]))

    def mark_failed(owner_value, plain: str | None = None):
        failed.add(owner_value)
        if summary["error"] is None and plain:
            summary["error"] = plain

    for src in sources:
        owner_value = src.get("owner")
        if _is_fresh(src.get("checked"), src.get("error"), max_age):
            continue
        if time.monotonic() >= deadline:
            plain = _REPLY_TEXTS["deadline"]
            if src["source"] == "resend":
                _set_domain_check_error(conn, src["id"], plain,
                                        old_error=src.get("error"))
            else:
                mailboxes.record_check_error(conn, owner_value, src["id"], plain)
            summary["errors"] += 1
            mark_failed(owner_value, plain)
            continue
        if src["source"] == "resend":
            summary["domains"] += 1
            try:
                res = check_domain(conn, src["row"], deadline)
            except Exception as e:
                plain = _REPLY_TEXTS["generic"]
                _set_domain_check_error(conn, src["id"], plain,
                                        old_error=src.get("error"),
                                        raw_error=_raw_error(e))
                res = {"new": 0, "replies": 0, "error": plain}
            summary["new"] += int(res.get("new", 0) or 0)
            summary["replies"] += int(res.get("replies", 0) or 0)
            if res.get("error"):
                summary["errors"] += 1
                mark_failed(owner_value, str(res.get("error")))
        else:
            summary["mailboxes"] += 1
            try:
                s = mailboxes.poll(conn, owner_value, src["id"])
                if not isinstance(s, dict):
                    s = {}
                summary["new"] += int(s.get("replies", 0) or 0)
                for k in ("replies", "bounces", "review"):
                    summary[k] += int(s.get(k, 0) or 0)
                errs = int(s.get("errors", 0) or 0)
                if errs:
                    plain = (s.get("error") or
                             "Outreach couldn’t read every email in this mailbox. "
                             "It will try again shortly.")
                    mailboxes.record_check_error(conn, owner_value, src["id"],
                                                 plain)
                    summary["errors"] += 1
                    mark_failed(owner_value, plain)
            except Exception as e:
                plain = mailboxes._plain_poll_error(e)
                mailboxes.record_check_error(conn, owner_value, src["id"], plain,
                                             raw_error=_raw_error(e))
                summary["errors"] += 1
                mark_failed(owner_value, plain)
    return summary, failed


def check_all(conn) -> tuple[dict, set]:
    """Check every connected reply source, least recently checked first,
    within CHECK_BUDGET. Returns (summary, owners whose check failed/\"didn't run)."""
    return _run_source_checks(conn, None, 0)


def check_owner(conn, owner: str, max_age: float = 120) -> tuple[dict, set]:
    """Same as check_all for one workspace owner, skipping sources checked OK
    within max_age seconds."""
    return _run_source_checks(conn, owner, max_age)


def connected_owners(conn) -> set:
    """Owners that have at least one connected reply source (None marks a
    shared NULL-owner domain)."""
    out = set()
    for r in conn.execute(
            "SELECT owner_email FROM sending_domains WHERE " +
            models.reply_source_condition()).fetchall():
        if r[0] is None:
            out.add(None)
        else:
            out.add(r[0])
    try:
        from . import mailboxes
        for owner, _ in mailboxes.verified_imap_boxes(conn):
            if owner:
                out.add(owner)
    except Exception:
        pass
    return out


# --------------------------------------------------------------------------
# Forwarding a copy to the member
# --------------------------------------------------------------------------

def _direct_control_free(value) -> str:
    return _clean_single_line(value)


def _reply_link() -> str | None:
    base = (config.PUBLIC_URL or "").strip().rstrip("/")
    return f"{base}/#/replies" if base else None


def _reply_person(row: dict) -> str:
    contact = (f"{row.get('contact_first') or ''} "
               f"{row.get('contact_last') or ''}".strip())
    return (str(row.get("from_name") or "").strip() or contact
            or str(row.get("from_email") or "").strip() or "Someone")


def _forward_text(row: dict) -> str:
    person = _reply_person(row)
    campaign = row.get("campaign_name") or "your campaign"
    from_email = row.get("from_email") or ""
    who = f"{person} <{from_email}>" if from_email else person
    lines = [f"{who} replied to your campaign “{campaign}”:"]
    body = (row.get("body") or "").strip()
    if body:
        lines.extend(["", body])
    names = dbmod.load_json(row.get("attachments"), [])
    names = [str(n) for n in names if str(n).strip()] if isinstance(names, list) else []
    if names:
        lines.extend(["", "Attachments: " + ", ".join(names),
                      "Attachments are in Resend, not in this email copy."])
    link = _reply_link()
    if link:
        lines.extend(["", f"Read and reply in Outreach: {link}"])
    return "\n".join(lines) + "\n"


def _domain_candidates(conn, owners: list[str]) -> dict:
    """owner_key -> verified provider sending domains (one query), with a
    NULL-owner shared domain used when the owner has no own domain."""
    if not owners:
        return {}
    out: dict = {}
    shared: list[dict] = []
    norm = {_owner_key(o) for o in owners}
    rows = conn.execute(
        "SELECT * FROM sending_domains WHERE provider IS NOT NULL "
        "AND provider_secret_ref IS NOT NULL ORDER BY id").fetchall()
    for r in rows:
        d = dict(r)
        if (d.get("provider_status") or "").lower() != "verified":
            continue
        if not (d.get("from_email") or "").strip():
            continue
        if d.get("owner_email") is None:
            shared.append(d)
            continue
        okey = _owner_key(d.get("owner_email"))
        if okey in norm:
            out.setdefault(okey, []).append(d)
    for okey in norm:
        if not out.get(okey):
            out[okey] = list(shared)
    return out


def _pick_forward_domain(domains: list[dict], campaign_from: str | None) -> dict | None:
    if not domains:
        return None
    wanted = (campaign_from or "").strip().lower().rpartition("@")[2]
    ranked = sorted(
        enumerate(domains),
        key=lambda pair: (
            0 if ((pair[1].get("reply_status") or "").lower() == "verified") else 1,
            0 if wanted and (pair[1].get("domain") or "").lower() == wanted else 1,
            pair[0]))
    return ranked[0][1] if ranked else None


def forward_pending(conn, owner: str | None = None) -> dict:
    """Email a copy of each unforwarded human reply to its forward_to address.
    Best effort; attempts and a plain error are recorded on the reply row."""
    sql = (
        "SELECT r.*, cp.name AS campaign_name, cp.from_email AS campaign_from, "
        "       ct.first_name AS contact_first, ct.last_name AS contact_last "
        "FROM replies r "
        "LEFT JOIN campaigns cp ON cp.id=r.campaign_id "
        "LEFT JOIN contacts ct ON ct.id=r.contact_id "
        "WHERE r.kind='reply' AND r.forward_to IS NOT NULL AND r.forward_to!='' "
        "AND r.forwarded_at IS NULL "
        "AND r.forward_attempts < ?")
    args: list = [MAX_FORWARD_ATTEMPTS]
    if owner is not None:
        sql += " AND LOWER(IFNULL(r.owner_email,''))=LOWER(?)"
        args.append(owner)
    sql += " ORDER BY r.id LIMIT ?"
    args.append(MAX_FORWARD)
    rows = [dict(r) for r in conn.execute(sql, args).fetchall()]
    if not rows:
        return {"forwarded": 0, "failed": 0}
    owners = list({r.get("owner_email") or "" for r in rows})
    dom_map = _domain_candidates(conn, owners)
    creds_cache: dict = {}
    forwarded = failed = 0
    forward_deadline = time.monotonic() + FORWARD_BUDGET
    for row in rows:
        if time.monotonic() >= forward_deadline:
            break
        rid = int(row["id"])
        forward_to = (row.get("forward_to") or "").strip()
        if not forward_to:
            continue
        okey = _owner_key(row.get("owner_email"))
        domain = _pick_forward_domain(dom_map.get(okey) or [],
                                      row.get("campaign_from"))
        error = None
        sent = False
        creds = None
        if domain is None:
            error = _REPLY_TEXTS["forward_no_domain"]
        else:
            did = int(domain["id"])
            try:
                if did not in creds_cache:
                    creds_cache[did] = (
                        domain, _domain_creds(conn, domain))
                dom, creds = creds_cache[did]
                person = _reply_person(row)
                from_name = _clean_display_name(f"{person} via Outreach")
                provider = (dom.get("provider") or "").lower()
                if not providers.is_api_provider(provider):
                    raise ReplyError(_REPLY_TEXTS["forward_no_domain"])
                reply_to = row.get("reply_to") or row.get("from_email") or None
                providers.send(
                    provider, creds,
                    (dom.get("from_email") or "").strip(),
                    from_name,
                    forward_to,
                    row.get("subject") or "",
                    _forward_text(row),
                    html=None, message_id=None,
                    reply_to=reply_to,
                    headers={"Auto-Submitted": "auto-generated"},
                    idempotency_key=f"reply-copy-{rid}")
                sent = True
            except ReplyError as e:
                error = str(e)
            except providers.ProviderError as e:
                error = _plain_provider_error(e, "forward") \
                    if getattr(e, "status", None) in (401, 403, 429) \
                    else _REPLY_TEXTS["forward_generic"]
                try:
                    models.log_event(
                        conn, "reply_forward_failed",
                        f"Copy of reply {rid} was not sent",
                        entity=f"reply:{rid}",
                        meta={"error": _raw_error(e, creds)})
                except Exception:
                    pass
            except Exception as e:
                error = _REPLY_TEXTS["forward_generic"]
                try:
                    models.log_event(
                        conn, "reply_forward_failed",
                        f"Copy of reply {rid} was not sent",
                        entity=f"reply:{rid}",
                        meta={"error": _raw_error(e, creds)})
                except Exception:
                    pass
        if sent:
            conn.execute(
                "UPDATE replies SET forward_attempts=forward_attempts+1, "
                "forwarded_at=?, forward_error=NULL WHERE id=?",
                (_now_iso(), rid))
            forwarded += 1
        else:
            conn.execute(
                "UPDATE replies SET forward_attempts=forward_attempts+1, "
                "forward_error=? WHERE id=?",
                (error or _REPLY_TEXTS["forward_generic"], rid))
            failed += 1
        dbmod.safe_commit(conn)
    return {"forwarded": forwarded, "failed": failed}
