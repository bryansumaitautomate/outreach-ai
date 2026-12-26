"""Email service providers (ESP) — "connect a domain and send from it".

Bring-your-own-key, per member (like AI drafting): a member supplies their own
provider API key, the app registers the sending domain with the provider, shows
the exact DNS records to publish, polls verification, and — once verified —
sends from any address on that domain through the provider's HTTPS API.

Design / safety:
* stdlib only (urllib) — no third-party SDK, consistent with the rest of the
  app. Every request goes to a FIXED provider host built from the constants
  below; the domain and ids only ever fill a path segment or a JSON field, so
  there is no SSRF surface (the caller can never steer the host).
* API keys are encrypted at rest (outreach/secrets.py) and never returned to
  the client. This module takes already-decrypted creds for one call.
* The approval gate is untouched: this module only transmits what it is given.

Two kinds of provider:
* ``api``  — fully integrated here (add domain, fetch records, verify, send):
             Resend, Postmark.
* ``smtp`` — guided setup that routes to the existing "My Mailbox" SMTP connect
             because the provider runs an SMTP relay: SendGrid, Amazon SES.
             (These need no code here beyond the guidance/catalog.)
"""
from __future__ import annotations

import hashlib
import http.client
import json
import urllib.error
import urllib.parse
import urllib.request

_TIMEOUT = 20
_UA = "outreach-ai/1.0 (+https://outreach-ai.vercel.app)"


class ProviderError(RuntimeError):
    """A provider API call failed. The message is safe to show the user.
    ``unconfirmed`` means the request was delivered but no usable answer came
    back, so the provider may have acted on it."""

    def __init__(self, message: str, unconfirmed: bool = False,
                 status: int | None = None, name: str | None = None):
        super().__init__(message)
        self.unconfirmed = unconfirmed
        self.status = status
        self.name = name


# --------------------------------------------------------------------------
# Tiny stdlib JSON-over-HTTPS helper (fixed hosts only — see module docstring)
# --------------------------------------------------------------------------

def _http(method: str, url: str, headers: dict, body=None,
          _opener=None) -> tuple[int, dict]:
    """One JSON request. Returns (status, parsed-body). Network/transport
    failures raise ProviderError; HTTP error *responses* are returned so the
    caller can read the provider's error message. ``_opener`` is a seam for
    tests (defaults to urllib.request.urlopen)."""
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method)
    for k, v in headers.items():
        req.add_header(k, v)
    # A real User-Agent is required: provider APIs sit behind CDNs (e.g.
    # Cloudflare) that block Python's default "Python-urllib/x" signature with
    # a 1010 "browser_signature_banned". Generic + non-personal on purpose.
    if not req.has_header("User-agent"):
        req.add_header("User-Agent", _UA)
    opener = _opener or urllib.request.urlopen
    try:
        with opener(req, timeout=_TIMEOUT) as resp:
            raw = resp.read().decode("utf-8", "replace")
            status = getattr(resp, "status", None) or resp.getcode()
            return int(status), (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as e:  # a 4xx/5xx with a body
        raw = e.read().decode("utf-8", "replace") if hasattr(e, "read") else ""
        try:
            payload = json.loads(raw) if raw.strip() else {}
        except ValueError:
            payload = {"message": raw[:300]}
        return int(e.code), payload
    except urllib.error.URLError as e:      # the request never got through
        raise ProviderError(f"could not reach the email provider: {e}") from e
    except (http.client.HTTPException, OSError, ValueError) as e:
        raise ProviderError(f"could not reach the email provider: {e}",
                            unconfirmed=True) from e


def _rec(label, rtype, name, value, ttl="Auto", priority=None, status=None) -> dict:
    """Normalize one DNS record to the shape the UI and verifier expect."""
    return {"label": label, "type": rtype, "name": name, "value": value,
            "ttl": ttl, "priority": priority, "status": status}


def _err_name(payload) -> str | None:
    """Provider error `name`/`code` when present (e.g. restricted_api_key)."""
    if isinstance(payload, dict):
        for k in ("name", "code", "type"):
            v = payload.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
        err = payload.get("error") or payload.get("errors")
        if isinstance(err, str) and err.strip() and not any(
                ch.isspace() for ch in err.strip()):
            return err.strip()
        if isinstance(err, dict):
            for k in ("name", "code", "type"):
                v = err.get(k)
                if isinstance(v, str) and v.strip():
                    return v.strip()
        if isinstance(err, list) and err and isinstance(err[0], dict):
            for k in ("name", "code", "type"):
                v = err[0].get(k)
                if isinstance(v, str) and v.strip():
                    return v.strip()
    return None


def _err(label: str, payload, status: int) -> str:
    """Best-effort human message from a provider error body, across the shapes
    the providers actually use. Always ends up something the user can act on —
    never a bare 'API error' with no HTTP status to go on."""
    if isinstance(payload, dict):
        for k in ("message", "Message", "error_description", "detail"):
            v = payload.get(k)
            if isinstance(v, str) and v.strip():
                return v
        err = payload.get("error") or payload.get("errors")
        if isinstance(err, str) and err.strip():
            return err
        if isinstance(err, list) and err and isinstance(err[0], dict):
            v = err[0].get("message") or err[0].get("detail")
            if isinstance(v, str) and v.strip():
                return v
        if isinstance(err, dict):
            v = err.get("message") or err.get("type")
            if isinstance(v, str) and v.strip():
                return v
        name = payload.get("name")
        if isinstance(name, str) and name.strip():
            return f"{label}: {name} (HTTP {status})"
    return f"{label} API error (HTTP {status})"


# ==========================================================================
# Resend  (https://resend.com)
# ==========================================================================

_RESEND_BASE = "https://api.resend.com"
RESEND_REGIONS = ("us-east-1", "eu-west-1", "sa-east-1", "ap-northeast-1")


def _resend_headers(creds: dict) -> dict:
    return {"Authorization": f"Bearer {creds.get('api_key', '')}",
            "Content-Type": "application/json", "Accept": "application/json"}


def _resend_receiving_mx(records) -> dict | None:
    """The MX record used for receiving at a Resend domain, if any."""
    mx = [r for r in (records or [])
          if isinstance(r, dict)
          and str(r.get("type") or "").strip().upper() == "MX"]
    if not mx:
        return None
    preferred = [r for r in mx
                 if "receiv" in str(r.get("record") or "").lower()]
    if preferred:
        return preferred[0]
    if len(mx) > 1:
        # A sending domain also has a "send" MX (the SPF feedback record);
        # ignore those when choosing the receiving one.
        rest = [r for r in mx
                if not str(r.get("name") or "").strip().lower().startswith("send")]
        return rest[0] if rest else None
    return mx[0]


def _resend_sending_partial_ok(p: dict) -> bool:
    caps = p.get("capabilities")
    caps = caps if isinstance(caps, dict) else {}
    if str(caps.get("sending") or "").strip().lower() == "disabled":
        return False
    records = [r for r in (p.get("records") or []) if isinstance(r, dict)]
    recv = _resend_receiving_mx(records)
    sending = [r for r in records if r is not recv]
    if not sending:
        return False
    return all(str(r.get("status") or "").strip().lower() == "verified"
               for r in sending)


def _resend_status(raw="", p: dict | None = None) -> str:
    """Sending status. A domain with receiving enabled can sit in
    partially_verified / partially_failed; its sending side is still verified
    when sending isn't disabled and every non-receiving record is verified."""
    if isinstance(raw, dict):
        p, raw = raw, raw.get("status")
    raw = (raw or "").lower()
    if raw == "verified":
        return "verified"
    if raw.startswith("partially_"):
        return "verified" if (isinstance(p, dict) and
                              _resend_sending_partial_ok(p)) else "pending"
    if raw in ("failed", "temporary_failure"):
        return "failed"
    return "pending"          # not_started / pending / partially_*


def _resend_reply_status(p: dict) -> str:
    """Receiving status for a Resend reply domain."""
    if not isinstance(p, dict):
        p = {"status": p}
    raw = str(p.get("status") or "").strip().lower()
    records = p.get("records") or []
    if raw == "verified":
        return "verified"
    mx = _resend_receiving_mx(records)
    if mx is not None and str(mx.get("status") or "").strip().lower() == "verified":
        return "verified"
    if raw in ("failed", "temporary_failure"):
        return "failed"
    return "pending"


def _resend_records(records) -> list[dict]:
    out = []
    for r in records or []:
        out.append(_rec(r.get("record") or r.get("type") or "DNS",
                        r.get("type") or "TXT", r.get("name") or "",
                        r.get("value") or "", r.get("ttl") or "Auto",
                        r.get("priority"), r.get("status")))
    return out


def resend_account_domains(creds: dict, _opener=None) -> list[dict]:
    """Every domain in the Resend account (empty list if the lookup fails)."""
    st, p = _http("GET", f"{_RESEND_BASE}/domains", _resend_headers(creds),
                  _opener=_opener)
    if st >= 400:
        return []
    return p.get("data") or p.get("domains") or []


def _resend_pick(items: list, domain: str) -> "dict | None":
    """The best existing match for `domain`: a verified one if any, else the
    first. Resend can hold more than one object for the same name (e.g. a stray
    duplicate from an earlier connect), so a verified match must win."""
    matches = [d for d in items
               if (d.get("name") or "").lower() == domain.lower()]
    if not matches:
        return None
    return next((d for d in matches
                 if (d.get("status") or "").lower() == "verified"), matches[0])


def _resend_get(creds: dict, did: str, _opener=None) -> "dict | None":
    st, p = _http("GET", f"{_RESEND_BASE}/domains/{did}", _resend_headers(creds),
                  _opener=_opener)
    return p if st < 400 else None


def _resend_adopt(creds: dict, match: dict, region: str, _opener=None) -> dict:
    full = _resend_get(creds, match.get("id"), _opener=_opener) or match
    return {"remote_id": match.get("id"),
            "status": _resend_status(full),
            "records": _resend_records(full.get("records")),
            "region": full.get("region") or region}


def resend_connect(creds: dict, domain: str, region: str | None = None,
                   _opener=None) -> dict:
    region = region if region in RESEND_REGIONS else "us-east-1"
    # Look up FIRST and adopt an existing domain (preferring a verified one):
    # Resend will happily create a second object for a name it already has, so
    # creating blindly can strand us on an unverified duplicate.
    items = resend_account_domains(creds, _opener=_opener)
    match = _resend_pick(items, domain)
    if match:
        return _resend_adopt(creds, match, region, _opener=_opener)
    st, p = _http("POST", f"{_RESEND_BASE}/domains", _resend_headers(creds),
                  {"name": domain, "region": region}, _opener=_opener)
    if st >= 400:
        # Race or the list call failed: re-check before giving up.
        match = _resend_pick(resend_account_domains(creds, _opener=_opener), domain)
        if match:
            return _resend_adopt(creds, match, region, _opener=_opener)
        raise ProviderError(_err("Resend", p, st), status=st,
                             name=_err_name(p))
    return {"remote_id": p.get("id"), "status": _resend_status(p),
            "records": _resend_records(p.get("records")), "region": region}


def resend_refresh(creds: dict, remote_id: str, _opener=None, **_) -> dict:
    # Verifying is asynchronous: trigger it, then read the current state.
    _http("POST", f"{_RESEND_BASE}/domains/{remote_id}/verify",
          _resend_headers(creds), _opener=_opener)
    st, p = _http("GET", f"{_RESEND_BASE}/domains/{remote_id}",
                  _resend_headers(creds), _opener=_opener)
    if st >= 400:
        raise ProviderError(_err("Resend", p, st), status=st,
                             name=_err_name(p))
    return {"status": _resend_status(p),
            "records": _resend_records(p.get("records"))}


def _resend_receiving_enabled(p: dict) -> bool:
    caps = p.get("capabilities") if isinstance(p, dict) else None
    return isinstance(caps, dict) and \
        str(caps.get("receiving") or "").strip().lower() == "enabled"


def _resend_reply_adopt(creds: dict, match: dict, name: str, region: str,
                        _opener=None) -> dict:
    """Adopt an existing Resend domain for receiving: make sure Receiving is
    enabled (PATCH when it isn't) and read its current records/status."""
    did = match.get("id")
    full = _resend_get(creds, did, _opener=_opener) or match
    if not _resend_receiving_enabled(full):
        st, p = _http("PATCH", f"{_RESEND_BASE}/domains/{did}",
                      _resend_headers(creds),
                      {"capabilities": {"receiving": "enabled"}},
                      _opener=_opener)
        if st >= 400:
            raise ProviderError(_err("Resend", p, st), status=st,
                             name=_err_name(p))
        if isinstance(p, dict) and any(
                k in p for k in ("records", "status", "capabilities")):
            merged = dict(full)
            merged.update(p)
            full = merged
        else:
            updated = _resend_get(creds, did, _opener=_opener)
            if updated:
                full = updated
    return {"remote_id": did,
            "status": _resend_reply_status(full),
            "records": _resend_records(full.get("records")),
            "region": full.get("region") or region}


def resend_reply_connect(creds: dict, name: str, region: str | None = None,
                         _opener=None) -> dict:
    """Create (or adopt) a Resend domain for receiving replies at `name`."""
    region = region if region in RESEND_REGIONS else "us-east-1"
    items = resend_account_domains(creds, _opener=_opener)
    match = _resend_pick(items, name)
    if match:
        return _resend_reply_adopt(creds, match, name, region, _opener=_opener)
    st, p = _http(
        "POST", f"{_RESEND_BASE}/domains", _resend_headers(creds),
        {"name": name, "region": region,
         "capabilities": {"sending": "disabled", "receiving": "enabled"}},
        _opener=_opener)
    if st >= 400:
        match = _resend_pick(resend_account_domains(creds, _opener=_opener),
                             name)
        if match:
            return _resend_reply_adopt(creds, match, name, region,
                                       _opener=_opener)
        raise ProviderError(_err("Resend", p, st), status=st,
                             name=_err_name(p))
    full = p if isinstance(p, dict) else {}
    if full.get("id") and "records" not in full and "status" not in full:
        got = _resend_get(creds, full.get("id"), _opener=_opener)
        if got:
            full = got
    return {"remote_id": full.get("id") or "",
            "status": _resend_reply_status(full),
            "records": _resend_records(full.get("records")),
            "region": full.get("region") or region}


def resend_reply_refresh(creds: dict, remote_id: str, _opener=None,
                         **_) -> dict:
    _http("POST", f"{_RESEND_BASE}/domains/{remote_id}/verify",
          _resend_headers(creds), _opener=_opener)
    st, p = _http("GET", f"{_RESEND_BASE}/domains/{remote_id}",
                  _resend_headers(creds), _opener=_opener)
    if st >= 400:
        raise ProviderError(_err("Resend", p, st), status=st,
                             name=_err_name(p))
    return {"status": _resend_reply_status(p),
            "records": _resend_records(p.get("records"))}


def resend_received_list(creds: dict, after=None, _opener=None) -> dict:
    url = f"{_RESEND_BASE}/emails/receiving?limit=100"
    if after not in (None, ""):
        url += "&after=" + urllib.parse.quote(str(after), safe="")
    st, p = _http("GET", url, _resend_headers(creds), _opener=_opener)
    if st >= 400:
        raise ProviderError(_err("Resend", p, st), status=st,
                             name=_err_name(p))
    return p if isinstance(p, dict) else {}


def resend_received_get(creds: dict, received_id: str, _opener=None) -> dict:
    rid = urllib.parse.quote(str(received_id), safe="")
    st, p = _http("GET", f"{_RESEND_BASE}/emails/receiving/{rid}",
                  _resend_headers(creds), _opener=_opener)
    if st >= 400:
        raise ProviderError(_err("Resend", p, st), status=st,
                             name=_err_name(p))
    return p if isinstance(p, dict) else {}


def resend_send(creds: dict, from_email, from_name, to, subject, text, html,
                message_id=None, reply_to=None, headers=None,
                idempotency_key=None, _opener=None) -> str:
    frm = f"{from_name} <{from_email}>" if from_name else from_email
    payload = {"from": frm, "to": [to], "subject": subject or ""}
    if text is not None:
        payload["text"] = text
    if html:
        payload["html"] = html
    if reply_to:
        payload["reply_to"] = reply_to
    hdrs: dict = {}
    if message_id is not None:
        from . import msgid
        hdrs["Message-ID"] = msgid.make(message_id)
    if isinstance(headers, dict):
        for k, v in headers.items():
            if k and v is not None:
                hdrs[str(k)] = str(v)
    if hdrs:
        payload["headers"] = hdrs
    send_headers = _resend_headers(creds)
    if idempotency_key:
        send_headers["Idempotency-Key"] = str(idempotency_key)
    elif message_id is not None:
        # If Resend accepted an email but the reply was lost, the retry carries
        # the same key and Resend does not send it a second time (24 h window).
        # reply_to is excluded: turning replies on must not change the key.
        digest_payload = {k: v for k, v in payload.items()
                          if k != "reply_to"}
        digest = hashlib.sha256(
            json.dumps(digest_payload, sort_keys=True).encode("utf-8"))
        send_headers["Idempotency-Key"] = (
            f"outreach-{message_id}-{digest.hexdigest()[:32]}")
    try:
        st, p = _http("POST", f"{_RESEND_BASE}/emails", send_headers,
                      payload, _opener=_opener)
    except ProviderError as e:
        if message_id is not None or idempotency_key:
            e.unconfirmed = False       # the key above makes a retry safe
        raise
    if st >= 400:
        raise ProviderError(_err("Resend", p, st), status=st,
                             name=_err_name(p))
    return p.get("id") or ""


# ==========================================================================
# Postmark  (https://postmarkapp.com)
#   Domains are managed with an ACCOUNT token; sending uses a SERVER token.
# ==========================================================================

_PM_BASE = "https://api.postmarkapp.com"


def _pm_headers(token: str, content=True) -> dict:
    h = {"X-Postmark-Account-Token": token, "Accept": "application/json"}
    if content:
        h["Content-Type"] = "application/json"
    return h


def _pm_send_headers(token: str) -> dict:
    return {"X-Postmark-Server-Token": token, "Accept": "application/json",
            "Content-Type": "application/json"}


def _pm_status(p: dict) -> str:
    if p.get("DKIMVerified") and p.get("ReturnPathDomainVerified"):
        return "verified"
    return "pending"


def _pm_records(p: dict) -> list[dict]:
    out = []
    dkim_host = p.get("DKIMPendingHost") or p.get("DKIMHost")
    dkim_val = p.get("DKIMPendingTextValue") or p.get("DKIMTextValue")
    if dkim_host and dkim_val:
        out.append(_rec("DKIM", "TXT", dkim_host, dkim_val))
    rp = p.get("ReturnPathDomain")
    rp_val = p.get("ReturnPathDomainCNAMEValue")
    if rp and rp_val:
        out.append(_rec("Return-Path", "CNAME", rp, rp_val))
    return out


def postmark_connect(creds: dict, domain: str, region=None, _opener=None) -> dict:
    return_path = f"pm-bounces.{domain}"
    st, p = _http("POST", f"{_PM_BASE}/domains",
                  _pm_headers(creds.get("account_token", "")),
                  {"Name": domain, "ReturnPathDomain": return_path},
                  _opener=_opener)
    if st >= 400:
        raise ProviderError(_err("Postmark", p, st))
    return {"remote_id": str(p.get("ID") or ""), "status": _pm_status(p),
            "records": _pm_records(p), "return_path_domain": return_path}


def postmark_refresh(creds: dict, remote_id: str, _opener=None, **_) -> dict:
    tok = creds.get("account_token", "")
    # Ask Postmark to (re)check both DNS records, then read current state.
    for path in (f"/domains/{remote_id}/verifyDkim",
                 f"/domains/{remote_id}/verifyReturnPath"):
        _http("PUT", f"{_PM_BASE}{path}", _pm_headers(tok, content=False),
              _opener=_opener)
    st, p = _http("GET", f"{_PM_BASE}/domains/{remote_id}", _pm_headers(tok),
                  _opener=_opener)
    if st >= 400:
        raise ProviderError(_err("Postmark", p, st))
    return {"status": _pm_status(p), "records": _pm_records(p)}


def postmark_send(creds: dict, from_email, from_name, to, subject, text, html,
                  message_id=None, reply_to=None, headers=None,
                  idempotency_key=None, _opener=None) -> str:
    frm = f"{from_name} <{from_email}>" if from_name else from_email
    payload = {"From": frm, "To": to, "Subject": subject or "",
               "MessageStream": "outbound"}
    if text is not None:
        payload["TextBody"] = text
    if html:
        payload["HtmlBody"] = html
    if reply_to:
        if isinstance(reply_to, (list, tuple)):
            rt = ", ".join(str(x) for x in reply_to if x)
        else:
            rt = str(reply_to)
        if rt:
            payload["ReplyTo"] = rt
    hdrs: dict = {}
    if message_id is not None:
        from . import msgid
        hdrs["Message-ID"] = msgid.make(message_id)
    if isinstance(headers, dict):
        for k, v in headers.items():
            if k and v is not None:
                hdrs[str(k)] = str(v)
    if hdrs:
        payload["Headers"] = [{"Name": k, "Value": v}
                              for k, v in hdrs.items()]
    st, p = _http("POST", f"{_PM_BASE}/email",
                  _pm_send_headers(creds.get("server_token", "")), payload,
                  _opener=_opener)
    if st >= 400 or int(p.get("ErrorCode", 0) or 0) != 0:
        # A gateway error without Postmark's own error code settles nothing,
        # and Postmark has no key that would make a repeat safe.
        raise ProviderError(_err("Postmark", p, st),
                            unconfirmed=st in (500, 502, 504) and "ErrorCode" not in p)
    return str(p.get("MessageID") or "")


# ==========================================================================
# Registry
# ==========================================================================

# Each entry: how to present the provider (catalog, below) and — for api
# providers — the three callables (connect, refresh, send).
_API = {
    "resend": {"connect": resend_connect, "refresh": resend_refresh,
               "send": resend_send},
    "postmark": {"connect": postmark_connect, "refresh": postmark_refresh,
                 "send": postmark_send},
}

# Catalog drives the UI picker + guided setup. No secrets here.
CATALOG = {
    "resend": {
        "label": "Resend", "kind": "api", "needs_region": True,
        "regions": list(RESEND_REGIONS),
        "signup_url": "https://resend.com/signup",
        "keys_url": "https://resend.com/api-keys",
        "docs_url": "https://resend.com/docs/dashboard/domains/introduction",
        "blurb": "Cleanest API and a free tier (3,000 emails/mo). Fastest to "
                 "set up — recommended if you don't already have a provider.",
        "key_fields": [
            {"name": "api_key", "label": "API key", "placeholder": "re_…",
             "help": "Resend → API Keys → Create API Key (Full access)."}],
        "verify_note": "On Resend's free tier you can only email your own "
                       "verified address until the domain is verified — after "
                       "that it opens up to anyone.",
        "steps": [
            "Create a free account at resend.com and confirm your email.",
            "Open API Keys → Create API Key with Full access, and copy it (re_…).",
            "Paste the key below with your domain and the From address you'll send as.",
            "Click Connect — we add the domain to Resend and show you the exact DNS records.",
            "Add those records at your DNS host (e.g. GoDaddy), then click Check / Verify.",
        ],
    },
    "postmark": {
        "label": "Postmark", "kind": "api", "needs_region": False,
        "signup_url": "https://account.postmarkapp.com/sign_up",
        "keys_url": "https://account.postmarkapp.com/api_tokens",
        "docs_url": "https://postmarkapp.com/support/article/1113-how-do-i-manage-domains-using-the-api",
        "blurb": "Transactional-focused with strong deliverability. Needs two "
                 "tokens: an Account token (to manage the domain) and a Server "
                 "token (to send).",
        "key_fields": [
            {"name": "account_token", "label": "Account API token",
             "help": "Postmark → Account → API Tokens (manages the domain)."},
            {"name": "server_token", "label": "Server API token",
             "help": "Postmark → your Server → API Tokens (sends the mail)."}],
        "steps": [
            "Create a Postmark account (a free sandbox server is fine to start).",
            "Copy your Account API token (Account → API Tokens) and a Server token (Servers → your server → API Tokens).",
            "Paste both below with your domain and From address.",
            "Click Connect — we register the domain and show the DKIM + Return-Path records.",
            "Add those records at your DNS host, then click Check / Verify.",
        ],
    },
    "sendgrid": {
        "label": "SendGrid", "kind": "smtp",
        "signup_url": "https://signup.sendgrid.com/",
        "docs_url": "https://www.twilio.com/docs/sendgrid/ui/account-and-settings/how-to-set-up-domain-authentication",
        "blurb": "Connect via SendGrid's SMTP relay. You authenticate the "
                 "domain in the SendGrid dashboard, then connect it here as a "
                 "mailbox.",
        "smtp": {"host": "smtp.sendgrid.net", "port": 587,
                 "security": "starttls", "user": "apikey",
                 "password_help": "Use the literal username 'apikey' and your "
                                  "SendGrid API key as the password."},
        "steps": [
            "In SendGrid, open Settings → Sender Authentication → Authenticate Your Domain.",
            "Add the CNAME records SendGrid gives you at your DNS host, then click Verify in SendGrid.",
            "Create an API key (Settings → API Keys) with Mail Send permission.",
            "Come back and open My Mailbox → Connect a mailbox.",
            "Use host smtp.sendgrid.net, port 587 (STARTTLS), username 'apikey', password = your API key.",
        ],
    },
    "ses": {
        "label": "Amazon SES", "kind": "smtp",
        "signup_url": "https://aws.amazon.com/ses/",
        "docs_url": "https://docs.aws.amazon.com/ses/latest/dg/send-email-smtp.html",
        "blurb": "Cheapest at scale. Connect via the SES SMTP endpoint. You "
                 "verify the domain in AWS and create SMTP credentials, then "
                 "connect it here as a mailbox.",
        "smtp": {"host": "email-smtp.us-east-1.amazonaws.com", "port": 587,
                 "security": "starttls", "user": "",
                 "password_help": "AWS → SES → SMTP settings → Create SMTP "
                                  "credentials (an IAM SMTP user + password). "
                                  "Use the SMTP endpoint for YOUR region."},
        "steps": [
            "In AWS SES, open Verified identities → Create identity → Domain, and add your domain.",
            "Publish the DKIM CNAME records SES gives you at your DNS host; SES marks the domain verified.",
            "Request production access (move out of the SES sandbox) to email anyone.",
            "Open SES → SMTP settings → Create SMTP credentials and copy the username + password.",
            "Come back and open My Mailbox → Connect a mailbox, using the SES SMTP endpoint for your region.",
        ],
    },
    "mailgun": {
        "label": "Mailgun", "kind": "smtp",
        "signup_url": "https://signup.mailgun.com/new/signup",
        "docs_url": "https://documentation.mailgun.com/docs/mailgun/user-manual/sending-messages/#smtp-relay",
        "blurb": "Developer-friendly, pay-as-you-go. Verify the domain in "
                 "Mailgun, then connect its SMTP relay here as a mailbox.",
        "smtp": {"host": "smtp.mailgun.org", "port": 587, "security": "starttls",
                 "user": "postmaster@yourdomain.com",
                 "password_help": "Mailgun → Sending → Domain settings → SMTP "
                                  "credentials (use smtp.eu.mailgun.org in the "
                                  "EU region)."},
        "steps": [
            "In Mailgun, add your domain (Sending → Domains → Add New Domain).",
            "Publish the TXT/MX/CNAME records Mailgun lists at your DNS host, then verify in Mailgun.",
            "Open Domain settings → SMTP credentials and copy the login + password.",
            "Come back and open My Mailbox → Connect a mailbox.",
            "Use host smtp.mailgun.org (or smtp.eu.mailgun.org), port 587 (STARTTLS).",
        ],
    },
    "brevo": {
        "label": "Brevo (Sendinblue)", "kind": "smtp",
        "signup_url": "https://www.brevo.com/",
        "docs_url": "https://help.brevo.com/hc/en-us/articles/7924908994450",
        "blurb": "Generous free tier. Authenticate the domain in Brevo, then "
                 "connect its SMTP relay here as a mailbox.",
        "smtp": {"host": "smtp-relay.brevo.com", "port": 587,
                 "security": "starttls", "user": "your Brevo login email",
                 "password_help": "Brevo → SMTP & API → SMTP → your SMTP key "
                                  "(not your account password)."},
        "steps": [
            "In Brevo, open Senders, Domains & Dedicated IPs → Domains → authenticate your domain.",
            "Add the DKIM/Brevo-code records at your DNS host, then verify in Brevo.",
            "Open SMTP & API → SMTP and copy your login + SMTP key.",
            "Come back and open My Mailbox → Connect a mailbox.",
            "Use host smtp-relay.brevo.com, port 587 (STARTTLS).",
        ],
    },
    "mailjet": {
        "label": "Mailjet", "kind": "smtp",
        "signup_url": "https://www.mailjet.com/",
        "docs_url": "https://documentation.mailjet.com/hc/en-us/articles/360043229473",
        "blurb": "Simple SMTP relay. Authenticate the domain in Mailjet, then "
                 "connect it here as a mailbox.",
        "smtp": {"host": "in-v3.mailjet.com", "port": 587, "security": "starttls",
                 "user": "your Mailjet API key",
                 "password_help": "Username = your API Key, password = your "
                                  "Secret Key (Account → API Key Management)."},
        "steps": [
            "In Mailjet, open Account → Sender domains & addresses and add/authenticate your domain.",
            "Publish the SPF/DKIM records Mailjet shows at your DNS host, then validate in Mailjet.",
            "Open Account → API Key Management and copy your API Key + Secret Key.",
            "Come back and open My Mailbox → Connect a mailbox.",
            "Use host in-v3.mailjet.com, port 587 (STARTTLS); username = API Key, password = Secret Key.",
        ],
    },
    "sparkpost": {
        "label": "SparkPost", "kind": "smtp",
        "signup_url": "https://www.sparkpost.com/",
        "docs_url": "https://developers.sparkpost.com/api/smtp/",
        "blurb": "High-deliverability SMTP relay. Verify the sending domain in "
                 "SparkPost, then connect it here as a mailbox.",
        "smtp": {"host": "smtp.sparkpostmail.com", "port": 587,
                 "security": "starttls", "user": "SMTP_Injection",
                 "password_help": "Username is the literal 'SMTP_Injection'; "
                                  "password = an API key with Send permission "
                                  "(use smtp.eu.sparkpostmail.com in the EU)."},
        "steps": [
            "In SparkPost, open Configuration → Sending Domains and add your domain.",
            "Publish the DKIM/SPF records at your DNS host, then verify in SparkPost.",
            "Create an API key (Configuration → API Keys) with Send permission.",
            "Come back and open My Mailbox → Connect a mailbox.",
            "Use host smtp.sparkpostmail.com, port 587; username 'SMTP_Injection', password = API key.",
        ],
    },
    "smtp2go": {
        "label": "SMTP2GO", "kind": "smtp",
        "signup_url": "https://www.smtp2go.com/",
        "docs_url": "https://support.smtp2go.com/hc/en-gb/articles/223216988-SMTP-Settings",
        "blurb": "Straightforward SMTP relay with a free tier. Verify the "
                 "sender domain, then connect it here as a mailbox.",
        "smtp": {"host": "mail.smtp2go.com", "port": 587, "security": "starttls",
                 "user": "your SMTP2GO username",
                 "password_help": "Settings → Users → SMTP user: username + "
                                  "password (ports 587, 2525 or 8025 also work)."},
        "steps": [
            "In SMTP2GO, open Sending → Verified Senders → Sender Domains and add your domain.",
            "Publish the CNAME records at your DNS host, then verify in SMTP2GO.",
            "Open Settings → Users and create/copy an SMTP username + password.",
            "Come back and open My Mailbox → Connect a mailbox.",
            "Use host mail.smtp2go.com, port 587 (STARTTLS).",
        ],
    },
    "mandrill": {
        "label": "Mailchimp Transactional (Mandrill)", "kind": "smtp",
        "signup_url": "https://mailchimp.com/features/transactional-email/",
        "docs_url": "https://mailchimp.com/developer/transactional/docs/smtp-integration/",
        "blurb": "Mailchimp's transactional relay. Verify + authenticate the "
                 "domain in Mandrill, then connect it here as a mailbox.",
        "smtp": {"host": "smtp.mandrillapp.com", "port": 587,
                 "security": "starttls", "user": "your Mailchimp account email",
                 "password_help": "Password = any Mandrill API key (Settings → "
                                  "SMTP & API Info)."},
        "steps": [
            "In Mandrill, open Settings → Domains and add + verify your sending domain.",
            "Add the SPF/DKIM records at your DNS host, then verify in Mandrill.",
            "Open Settings → SMTP & API Info and create an API key.",
            "Come back and open My Mailbox → Connect a mailbox.",
            "Use host smtp.mandrillapp.com, port 587; username = your account email, password = API key.",
        ],
    },
}


def catalog() -> list[dict]:
    """Provider list for the UI picker (no secrets). API providers first, then
    the guided-SMTP ones."""
    order = ["resend", "postmark", "sendgrid", "ses", "mailgun", "brevo",
             "mailjet", "sparkpost", "smtp2go", "mandrill"]
    # Any provider added to CATALOG but missing from `order` still shows, last.
    order += [k for k in CATALOG if k not in order]
    return [dict(CATALOG[k], id=k) for k in order if k in CATALOG]


def is_api_provider(provider: str) -> bool:
    return provider in _API


def key_field_names(provider: str) -> list[str]:
    return [f["name"] for f in CATALOG.get(provider, {}).get("key_fields", [])]


def connect_domain(provider: str, creds: dict, domain: str,
                   region: str | None = None) -> dict:
    fn = _API.get(provider, {}).get("connect")
    if not fn:
        raise ProviderError(f"{provider} is not an API-connected provider")
    return fn(creds, domain, region=region)


def refresh_domain(provider: str, creds: dict, remote_id: str) -> dict:
    fn = _API.get(provider, {}).get("refresh")
    if not fn:
        raise ProviderError(f"{provider} is not an API-connected provider")
    return fn(creds, remote_id)


def send(provider: str, creds: dict, from_email, from_name, to, subject,
         text, html=None, message_id=None, reply_to=None, headers=None,
         idempotency_key=None) -> str:
    fn = _API.get(provider, {}).get("send")
    if not fn:
        raise ProviderError(f"{provider} cannot send through the API")
    return fn(creds, from_email, from_name, to, subject, text, html,
              message_id=message_id, reply_to=reply_to, headers=headers,
              idempotency_key=idempotency_key)
