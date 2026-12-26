"""HTTP server: static files + JSON API.

Security posture (local-first tool):
* Binds to 127.0.0.1 only (config.HOST is hardcoded to loopback).
* Static files: requests are resolved to real paths and served only if the
  resolved path is inside web/. Defeats `..`, URL-encoded and absolute-path
  traversal, and symlink escapes.
* State-changing requests (POST/PUT/DELETE) require a same-origin situation:
  the Origin header, when present, must match the loopback Host. Cross-site
  form posts from browsers carry an Origin, so they are refused.
* JSON request bodies are capped at 1 MiB (413 beyond that).
"""
from __future__ import annotations

import json
import re
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import api, config, db, nova
from .api import ApiError

MAX_BODY = 1024 * 1024          # 1 MiB JSON cap
MAX_NOVA_BODY = 4_200_000       # signed-in Nova attachments (base64)
DRAIN_CAP = 10 * 1024 * 1024    # bodies beyond this are never read (hard close)
STATIC_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".map": "application/json",
    ".md": "text/plain; charset=utf-8",
}

# Clean public addresses for the standalone legal pages. Exact matches only,
# so path-traversal protection still applies to every other static request.
STATIC_ALIASES = {
    "/terms": "/terms.html",
    "/terms/": "/terms.html",
    "/privacy": "/privacy.html",
    "/privacy/": "/privacy.html",
}

# (method, regex, handler, needs-id-group-names)
ROUTES = [
    ("GET",    r"^/api/meta$", api.meta),
    ("GET",    r"^/api/dashboard$", api.dashboard),
    ("GET",    r"^/api/companies$", api.companies_list),
    ("POST",   r"^/api/companies$", api.company_create),
    ("GET",    r"^/api/companies/(?P<company_id>\d+)$", api.company_get),
    ("PUT",    r"^/api/companies/(?P<company_id>\d+)$", api.company_update),
    ("DELETE", r"^/api/companies/(?P<company_id>\d+)$", api.company_delete),
    ("POST",   r"^/api/companies/(?P<company_id>\d+)/enrich$", api.company_enrich),
    ("POST",   r"^/api/companies/(?P<company_id>\d+)/enrich/save$", api.company_enrich_save),
    ("GET",    r"^/api/companies/(?P<company_id>\d+)/history$", api.company_history),
    ("GET",    r"^/api/contacts/(?P<contact_id>\d+)/history$", api.contact_history),
    ("GET",    r"^/api/campaigns/(?P<campaign_id>\d+)/history$", api.campaign_history),
    ("GET",    r"^/api/contacts$", api.contacts_list),
    ("GET",    r"^/api/contacts/(?P<contact_id>\d+)$", api.contact_get),
    ("POST",   r"^/api/contacts$", api.contact_create),
    ("PUT",    r"^/api/contacts/(?P<contact_id>\d+)$", api.contact_update),
    ("DELETE", r"^/api/contacts/(?P<contact_id>\d+)$", api.contact_delete),
    ("POST",   r"^/api/contacts/(?P<contact_id>\d+)/reverify$", api.contact_reverify),
    # Contact lists / folders.
    ("GET",    r"^/api/lists$", api.lists_list),
    ("POST",   r"^/api/lists$", api.list_create),
    ("PUT",    r"^/api/lists/(?P<list_id>\d+)$", api.list_update),
    ("DELETE", r"^/api/lists/(?P<list_id>\d+)$", api.list_delete),
    ("POST",   r"^/api/lists/(?P<list_id>\d+)/contacts$", api.list_add_contacts),
    ("DELETE", r"^/api/lists/(?P<list_id>\d+)/contacts/(?P<contact_id>\d+)$", api.list_remove_contact),
    ("GET",    r"^/api/campaigns$", api.campaigns_list),
    ("POST",   r"^/api/campaigns$", api.campaign_create),
    ("GET",    r"^/api/campaigns/(?P<campaign_id>\d+)$", api.campaign_get),
    ("PUT",    r"^/api/campaigns/(?P<campaign_id>\d+)$", api.campaign_update),
    ("DELETE", r"^/api/campaigns/(?P<campaign_id>\d+)$", api.campaign_delete),
    ("GET",    r"^/api/campaigns/(?P<campaign_id>\d+)/preview$", api.campaign_preview),
    ("POST",   r"^/api/campaigns/(?P<campaign_id>\d+)/preview$", api.campaign_preview_post),
    ("GET",    r"^/api/campaigns/(?P<campaign_id>\d+)/followups$", api.campaign_followups),
    ("DELETE", r"^/api/campaigns/(?P<campaign_id>\d+)/followups$", api.campaign_followups_withdraw),
    ("GET",    r"^/api/campaigns/(?P<campaign_id>\d+)/people$", api.campaign_people_list),
    ("POST",   r"^/api/campaigns/(?P<campaign_id>\d+)/people$", api.campaign_people_add),
    ("POST",   r"^/api/campaigns/(?P<campaign_id>\d+)/people/preview$", api.campaign_people_preview),
    ("POST",   r"^/api/campaigns/(?P<campaign_id>\d+)/people/import$", api.campaign_people_import),
    ("DELETE", r"^/api/campaigns/(?P<campaign_id>\d+)/people/(?P<contact_id>\d+)$", api.campaign_person_remove),
    ("POST",   r"^/api/campaigns/(?P<campaign_id>\d+)/people/(?P<contact_id>\d+)/add-back$", api.campaign_person_add_back),
    ("POST",   r"^/api/campaigns/(?P<campaign_id>\d+)/followups/approve$", api.campaign_followups_approve),
    ("POST",   r"^/api/campaigns/(?P<campaign_id>\d+)/generate$", api.campaign_generate),
    ("POST",   r"^/api/campaigns/(?P<campaign_id>\d+)/review$", api.campaign_review),
    ("POST",   r"^/api/campaigns/(?P<campaign_id>\d+)/approve-send$", api.campaign_approve_send),
    ("POST",   r"^/api/campaigns/(?P<campaign_id>\d+)/simulate-send$", api.campaign_simulate_send),
    ("POST",   r"^/api/campaigns/(?P<campaign_id>\d+)/send$", api.campaign_send),
    ("POST",   r"^/api/campaigns/(?P<campaign_id>\d+)/retry$", api.campaign_retry),
    ("POST",   r"^/api/messages/(?P<message_id>\d+)/confirm-sent$", api.message_confirm_sent),
    ("GET",    r"^/api/messages$", api.messages_list),
    ("GET",    r"^/api/messages/(?P<message_id>\d+)$", api.message_get),
    ("PUT",    r"^/api/messages/(?P<message_id>\d+)$", api.message_update),
    ("DELETE", r"^/api/messages/(?P<message_id>\d+)$", api.message_delete),
    ("POST",   r"^/api/messages/bulk$", api.messages_bulk),
    ("POST",   r"^/api/messages/(?P<message_id>\d+)/draft$", api.message_draft),
    ("GET",    r"^/api/ai/key$", api.ai_key_get),
    ("PUT",    r"^/api/ai/key$", api.ai_key_set),
    ("DELETE", r"^/api/ai/key$", api.ai_key_delete),
    ("POST",   r"^/api/ai/models$", api.ai_models),
    ("GET",    r"^/api/enrich/key$", api.enrich_key_get),
    ("PUT",    r"^/api/enrich/key$", api.enrich_key_set),
    ("DELETE", r"^/api/enrich/key$", api.enrich_key_delete),
    ("POST",   r"^/api/assistant/chat$", api.assistant_chat),
    ("GET",    r"^/api/places$", api.places_search),
    ("GET",    r"^/api/places/reverse$", api.places_reverse),
    ("GET",    r"^/api/places/company$", api.places_company),
    ("POST",   r"^/api/prospect/search$", api.prospect_search),
    ("POST",   r"^/api/prospect/import$", api.prospect_import),
    ("POST",   r"^/api/prospect/ai-plan$", api.prospect_ai_plan),
    ("POST",   r"^/api/prospect/ai-pick$", api.prospect_ai_pick),
    # My Mailbox: per-member sending identities (owner-scoped in the handlers).
    ("GET",    r"^/api/senders$", api.senders_list),
    ("GET",    r"^/api/mailboxes$", api.mailboxes_list),
    ("POST",   r"^/api/mailboxes$", api.mailbox_create),
    ("GET",    r"^/api/mailboxes/(?P<mailbox_id>\d+)$", api.mailbox_get),
    ("PUT",    r"^/api/mailboxes/(?P<mailbox_id>\d+)$", api.mailbox_update),
    ("DELETE", r"^/api/mailboxes/(?P<mailbox_id>\d+)$", api.mailbox_delete),
    ("POST",   r"^/api/mailboxes/(?P<mailbox_id>\d+)/verify-smtp$", api.mailbox_verify_smtp),
    ("POST",   r"^/api/mailboxes/(?P<mailbox_id>\d+)/verify-imap$", api.mailbox_verify_imap),
    ("POST",   r"^/api/mailboxes/(?P<mailbox_id>\d+)/send-test$", api.mailbox_send_test),
    ("POST",   r"^/api/mailboxes/(?P<mailbox_id>\d+)/poll$", api.mailbox_poll),
    ("POST",   r"^/api/messages/(?P<id>\d+)/(?P<action>approve|reject|restore|replied|bounced|schedule)$",
     None),  # handled specially below
    ("GET",    r"^/api/suppressions$", api.suppressions_list),
    ("POST",   r"^/api/suppressions$", api.suppressions_create),
    ("DELETE", r"^/api/suppressions/(?P<suppression_id>\d+)$", api.suppressions_delete),
    ("GET",    r"^/api/meetings$", api.meetings_list),
    ("POST",   r"^/api/meetings$", api.meetings_create),
    ("GET",    r"^/api/events$", api.events_list),
    ("GET",    r"^/api/domains$", api.domains_list),
    ("POST",   r"^/api/domains$", api.domain_create),
    ("DELETE", r"^/api/domains/(?P<domain_id>\d+)$", api.domain_delete),
    ("POST",   r"^/api/domains/(?P<domain_id>\d+)/verify$", api.domain_verify),
    ("GET",    r"^/api/providers$", api.providers_catalog),
    ("POST",   r"^/api/domains/(?P<domain_id>\d+)/provider/connect$", api.domain_provider_connect),
    ("POST",   r"^/api/domains/(?P<domain_id>\d+)/provider/refresh$", api.domain_provider_refresh),
    ("POST",   r"^/api/domains/(?P<domain_id>\d+)/provider/disconnect$", api.domain_provider_disconnect),
    ("POST",   r"^/api/domains/(?P<domain_id>\d+)/replies/enable$", api.domain_replies_enable),
    ("POST",   r"^/api/domains/(?P<domain_id>\d+)/replies/refresh$", api.domain_replies_refresh),
    ("POST",   r"^/api/domains/(?P<domain_id>\d+)/replies/update$", api.domain_replies_update),
    ("POST",   r"^/api/domains/(?P<domain_id>\d+)/replies/disable$", api.domain_replies_disable),
    ("GET",    r"^/api/replies$", api.replies_list),
    ("POST",   r"^/api/replies/check$", api.replies_check),
    ("POST",   r"^/api/replies/read-all$", api.replies_read_all),
    ("GET",    r"^/api/replies/(?P<reply_id>\d+)$", api.reply_get),
    ("POST",   r"^/api/replies/(?P<reply_id>\d+)/read$", api.reply_read),
    ("POST",   r"^/api/replies/(?P<reply_id>\d+)/delete$", api.reply_delete),
    ("GET",    r"^/api/domain-records$", api.domain_records),
    ("GET",    r"^/api/readiness$", api.readiness_get),
    ("POST",   r"^/api/readiness/smtp-check$", api.readiness_smtp_check),
    ("POST",   r"^/api/import/(?P<kind>contacts|companies)$", None),  # special
    ("GET",    r"^/api/export/(?P<kind>contacts|companies)$", None),  # special
]

# API paths reachable without a session. Everything else requires login.
PUBLIC_API = ("/api/auth/", "/api/meta", "/api/unsubscribe", "/api/worker/run",
              "/api/webhooks/")

SESSION_COOKIE = "outreach_session"
_SESSION_MAX_AGE = 7 * 24 * 3600  # 7 days, matches auth.SESSION_DAYS


class Handler(BaseHTTPRequestHandler):
    server_version = "OutreachLocal/0.1"
    protocol_version = "HTTP/1.1"

    # Injected by serve(): open sqlite connection + web root.
    conn: db.sqlite3.Connection
    sqlite_path: str | None = None   # set: each API request opens its own connection
    web_root: Path

    # ---- infrastructure ---------------------------------------------------

    def log_message(self, fmt, *args):  # quieter console, keep useful prefix
        print("[http] " + fmt % args)

    def _send(self, status: int, payload: bytes, ctype: str,
              extra_headers: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)

    def _json(self, status: int, obj) -> None:
        self._send(status, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _html(self, status: int, html: str) -> None:
        self._send(status, html.encode("utf-8"), "text/html; charset=utf-8")

    def _handle_unsubscribe(self, params: dict) -> None:
        """Public opt-out landing. A valid signed token adds the address to the
        suppression list (reason 'opt_out'); dispatch then skips it forever.
        No login — recipients are not members."""
        from . import unsubscribe, models
        import html as _h
        email = unsubscribe.verify_token(params.get("u"))
        if not email:
            self._html(400,
                "<!doctype html><meta charset=utf-8><title>Unsubscribe</title>"
                "<body style='font:16px system-ui;max-width:34rem;margin:4rem auto;padding:0 1rem'>"
                "<h1>Link not valid</h1><p>This unsubscribe link is invalid or "
                "incomplete. If you keep receiving unwanted email, reply to the "
                "message and ask to be removed.</p>")
            return
        try:
            models.add_suppression(self.conn, email=email, reason="opt_out",
                                   note="one-click unsubscribe")
        except Exception as e:  # never claim an opt-out that was not recorded
            print(f"[http] unsubscribe failed: {e!r}")
            self._html(503,
                "<!doctype html><meta charset=utf-8><title>Please try again</title>"
                "<body style='font:16px system-ui;max-width:34rem;margin:4rem auto;padding:0 1rem'>"
                "<h1>Please try again</h1><p>We could not save your request just "
                "now. Reload this page in a minute, or reply to the email and ask "
                "to be removed.</p>")
            return
        self._html(200,
            "<!doctype html><meta charset=utf-8><title>Unsubscribed</title>"
            "<body style='font:16px system-ui;max-width:34rem;margin:4rem auto;padding:0 1rem'>"
            "<h1>You're unsubscribed</h1><p><strong>" + _h.escape(email) +
            "</strong> has been removed. You will not receive further emails "
            "from this sender.</p>")

    def _handle_worker_run(self, params: dict) -> None:
        """Run one scheduled-sending pass. Gated by OUTREACH_WORKER_TOKEN (the
        endpoint is disabled unless the token is configured); the caller supplies
        it via the X-Worker-Token header or a ?token= param. Meant for a cron /
        serverless scheduler — not a browser session."""
        import hmac as _hmac
        from . import config, worker
        if not config.WORKER_TOKEN:
            self._json(404, {"error": "worker endpoint is disabled — set "
                                      "OUTREACH_WORKER_TOKEN to enable it"})
            return
        auth = self.headers.get("Authorization") or ""
        bearer = auth[7:] if auth[:7].lower() == "bearer " else ""
        supplied = (self.headers.get("X-Worker-Token") or bearer
                    or params.get("token") or "")
        if not _hmac.compare_digest(supplied.encode("utf-8", "replace"),
                                    config.WORKER_TOKEN.encode("utf-8")):
            self._json(403, {"error": "invalid worker token"})
            return
        self._json(200, worker.run_once(self.conn))

    def _handle_delivery_webhook(self) -> None:
        """Process an inbound provider delivery webhook (bounces/complaints).
        Disabled (404) until a provider + secret are set; signature-verified
        before anything is written (see outreach/webhooks.py)."""
        from . import webhooks
        raw = self._read_raw_body()  # ApiError (e.g. 413) handled by the caller
        try:
            result = webhooks.handle(self.conn, self.headers, raw)
        except webhooks.WebhookError as e:
            self._json(e.status, {"error": e.message})
            return
        self._json(200, result)

    def _loopback_hosts(self) -> set[str]:
        """The only acceptable Host headers: loopback names at the port this
        server actually bound. Never derived from the request itself."""
        port = self.server.server_address[1]
        return {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}

    def _host_allowed(self) -> bool:
        """Every request must carry an acceptable Host header; Host-less
        HTTP/1.1 requests are rejected.

        Local (default): only loopback names at the bound port, which blocks
        DNS-rebinding-style Host values. Hosted (OUTREACH_PUBLIC=1): the app
        sits behind the platform's HTTPS proxy, which sets the real domain
        as Host. If OUTREACH_ALLOWED_HOSTS is set it is enforced exactly;
        otherwise any non-empty Host is accepted (trusting the proxy)."""
        host = self.headers.get("Host")
        if not host:
            return False
        host = host.strip().lower()
        if config.PUBLIC:
            return host in config.ALLOWED_HOSTS if config.ALLOWED_HOSTS else True
        return host in self._loopback_hosts()

    def _origin_allowed(self) -> bool:
        """State-changing requests must present no Origin (curl/CLI) or a
        same-origin one; a cross-site browser post is refused (CSRF guard).

        Local (default): the Origin must match this loopback server exactly.
        Hosted (OUTREACH_PUBLIC=1): the Origin's host must equal the request
        Host — same-origin on whatever domain the deploy runs under, without
        hardcoding it. The request Host is validated separately above."""
        if self.command in ("GET", "HEAD", "OPTIONS"):
            return True
        origin = self.headers.get("Origin")
        if origin is None:
            return True  # Host validation still applies separately
        origin = origin.strip().lower()
        if config.PUBLIC:
            host = (self.headers.get("Host") or "").strip().lower()
            try:
                return bool(host) and urllib.parse.urlparse(origin).netloc == host
            except ValueError:
                return False
        port = self.server.server_address[1]
        allowed = {f"http://127.0.0.1:{port}", f"http://localhost:{port}",
                   f"http://[::1]:{port}"}
        return origin in allowed

    def _parse_content_length(self) -> int:
        """Parse Content-Length safely. Returns 0 when absent, -1 when the
        header is malformed or negative."""
        value = self.headers.get("Content-Length")
        if value is None:
            return 0
        try:
            length = int(value.strip())
        except (ValueError, AttributeError):
            return -1
        return length if length >= 0 else -1

    def _read_json_body(self, limit: int = MAX_BODY) -> dict:
        length = self._parse_content_length()
        if length < 0:
            self.close_connection = True
            raise ApiError(400, "invalid Content-Length header")
        too_big = f"request body exceeds {limit // 1024} KiB ({limit} bytes)"
        if length > DRAIN_CAP:
            # Beyond any reasonable size: do not read; drop the connection
            # so keep-alive cannot desync on unread bytes.
            self.close_connection = True
            raise ApiError(413, too_big)
        if length > limit:
            # Over the JSON limit but drainable: read and discard in bounded
            # chunks so the client reliably receives the 413 without a reset.
            remaining = length
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, 65536))
                if not chunk:
                    break
                remaining -= len(chunk)
            raise ApiError(413, too_big)
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return {}
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip()
        if ctype != "application/json":
            raise ApiError(415, "Content-Type must be application/json")
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise ApiError(400, "invalid JSON body")
        if not isinstance(obj, dict):
            raise ApiError(400, "JSON body must be an object")
        return obj

    def _read_raw_body(self) -> bytes:
        """Read the request body as raw bytes under the same size guards as
        _read_json_body, without parsing or a Content-Type requirement. Used
        where the exact bytes matter — e.g. verifying a webhook signature."""
        length = self._parse_content_length()
        if length < 0:
            self.close_connection = True
            raise ApiError(400, "invalid Content-Length header")
        if length > DRAIN_CAP:
            self.close_connection = True
            raise ApiError(413, f"request body exceeds {MAX_BODY // 1024} KiB")
        if length > MAX_BODY:
            remaining = length
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, 65536))
                if not chunk:
                    break
                remaining -= len(chunk)
            raise ApiError(413, f"request body exceeds {MAX_BODY // 1024} KiB")
        return self.rfile.read(length) if length else b""

    # ---- session cookie ----------------------------------------------------

    def _session_token(self) -> str | None:
        from http.cookies import SimpleCookie
        raw = self.headers.get("Cookie")
        if not raw:
            return None
        jar = SimpleCookie()
        try:
            jar.load(raw)
        except Exception:
            return None
        morsel = jar.get(SESSION_COOKIE)
        return morsel.value if morsel else None

    def _json_cookie(self, status: int, obj, set_cookie: str | None = None) -> None:
        payload = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send(status, payload, "application/json; charset=utf-8",
                   {"Set-Cookie": set_cookie} if set_cookie else None)

    @staticmethod
    def _cookie_flags() -> str:
        # HTTPS-only cookie in hosted mode (the platform terminates TLS);
        # omitted locally so the loopback http:// server still sets it.
        return "; Secure" if config.PUBLIC else ""

    @classmethod
    def _session_cookie_value(cls, token: str) -> str:
        return (f"{SESSION_COOKIE}={token}; Path=/; HttpOnly; SameSite=Strict"
                f"{cls._cookie_flags()}; Max-Age={_SESSION_MAX_AGE}")

    @classmethod
    def _clear_cookie_value(cls) -> str:
        return (f"{SESSION_COOKIE}=; Path=/; HttpOnly; SameSite=Strict"
                f"{cls._cookie_flags()}; Max-Age=0")

    def _me_payload(self, user) -> dict:
        """The signed-in user plus their active workspace, for /auth/me, login
        and register — so the client can label the workspace switcher at once."""
        from . import auth
        active = auth.active_workspace_for(self.conn, user)
        return {"email": user["email"], "display_name": user["display_name"],
                "workspace": active,
                "workspace_name": auth._workspace_name(self.conn, active),
                "workspace_owned": active == user["email"]}

    # ---- auth endpoints (need cookie access, handled here) -----------------

    def _handle_auth(self, path: str, body: dict) -> bool:
        """Handle /api/auth/*. Returns True if the request was consumed."""
        from . import auth
        if path == "/api/auth/status" and self.command == "GET":
            self._json(200, {"has_users": auth.has_users(self.conn),
                             "open_signup": config.OPEN_SIGNUP})
            return True
        if path == "/api/auth/me" and self.command == "GET":
            user = auth.validate_session(self.conn, self._session_token())
            if user is None:
                self._json(401, {"error": "not signed in"})
            else:
                self._json(200, {"user": self._me_payload(user)})
            return True
        if path == "/api/auth/register" and self.command == "POST":
            try:
                if auth.has_users(self.conn) and not config.OPEN_SIGNUP:
                    # Invite-only (default): only signed-in members may add
                    # members; the first account is created open (first-run
                    # setup). With OPEN_SIGNUP enabled, anyone may self-register.
                    if auth.validate_session(self.conn, self._session_token()) is None:
                        raise auth.AuthError("sign in first — only members can "
                                             "add members")
                uid = auth.register(self.conn, body.get("email") or "",
                                    body.get("password") or "",
                                    body.get("display_name") or "")
                token = auth.create_session(self.conn, uid)
            except auth.AuthError as e:
                self._json_cookie(400, {"error": str(e)})
                return True
            user = auth.validate_session(self.conn, token)
            self._json_cookie(200, {"user": self._me_payload(user)},
                              self._session_cookie_value(token))
            return True
        if path == "/api/auth/login" and self.command == "POST":
            try:
                token = auth.login(self.conn, body.get("email") or "",
                                   body.get("password") or "")
            except auth.AuthError as e:
                self._json_cookie(401 if "invalid" in str(e) else 429,
                                  {"error": str(e)})
                return True
            user = auth.validate_session(self.conn, token)
            self._json_cookie(200, {"user": self._me_payload(user)},
                              self._session_cookie_value(token))
            return True
        if path == "/api/auth/logout" and self.command == "POST":
            auth.delete_session(self.conn, self._session_token())
            self._json_cookie(200, {"ok": True}, self._clear_cookie_value())
            return True
        return False

    # ---- routing ----------------------------------------------------------

    def _dispatch(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        params = {k: v[0] for k, v in
                  urllib.parse.parse_qs(parsed.query, keep_blank_values=True).items()}

        if not self._host_allowed():
            # The request body was not read; drop the connection rather
            # than risk keep-alive desync on unread bytes.
            self.close_connection = True
            self._json(400, {"error": "untrusted Host header — this server "
                                      "answers only to loopback at its bound port"})
            return
        if not self._origin_allowed():
            self.close_connection = True   # body unread, same concern
            self._json(403, {"error": "cross-origin state change refused"})
            return

        # API?
        if path.startswith("/api/"):
            own = db.open_sqlite(self.sqlite_path) if self.sqlite_path else None
            if own:
                self.conn = own     # never share one between threads
            try:
                self._handle_api(path, params)
            except ApiError as e:
                self._json(e.status, dict({"error": e.message},
                                          **({"code": e.code} if e.code else {})))
            except Exception as e:  # noqa: BLE001 — convert to 500, log details
                print(f"[http] internal error on {path}: {e!r}")
                self._json(500, {"error": "Something went wrong on our side. "
                                          "Please try again."})
            finally:
                release = getattr(self.conn, "release", None)
                if release:          # Postgres: hand this thread's link back
                    release()
                if own:
                    del self.conn
                    own.close()
            return

        if self.command in ("GET", "HEAD"):
            self._serve_static(STATIC_ALIASES.get(path, path))
        else:
            self._json(405, {"error": "method not allowed"})

    def _handle_api(self, path: str, params: dict) -> None:
        from . import models
        models.set_actor(None)  # clear any stale actor if the thread is reused
        api.set_login_email(None)

        # Inbound delivery webhook (bounces/complaints): handled BEFORE the JSON
        # body is read, because signature verification needs the exact raw
        # bytes and the payload's Content-Type is the provider's, not ours.
        # No session; disabled (404) until a provider + secret are configured.
        if path == "/api/webhooks/delivery" and self.command == "POST":
            self._handle_delivery_webhook()
            return

        body_limit = MAX_BODY
        if self.command == "POST" and (
                re.fullmatch(r"/api/assistant/threads(?:/[1-9][0-9]{0,17})?", path)
                or re.fullmatch(
                    r"/api/campaigns/[1-9][0-9]{0,17}/people"
                    r"(?:/preview|/import)?", path)):
            from . import auth
            if auth.validate_session(self.conn, self._session_token()) is not None:
                body_limit = MAX_NOVA_BODY
        body = self._read_json_body(body_limit) if self.command in ("POST", "PUT") else {}

        # Membership gate: everything except /api/auth/* and /api/meta
        # requires a valid session cookie.
        if path.startswith("/api/auth/"):
            if self._handle_auth(path, body):
                return
            self._json(404, {"error": f"no route for {self.command} {path}"})
            return
        # Public opt-out landing — no session required (recipients aren't members).
        if path == "/api/unsubscribe" and self.command == "GET":
            self._handle_unsubscribe(params)
            return
        # Scheduled-sending worker trigger — token-gated (for cron), not a
        # session. Accept GET and POST: schedulers (Vercel Cron, GitHub
        # Actions) issue GET.
        if path == "/api/worker/run" and self.command in ("GET", "POST"):
            self._handle_worker_run(params)
            return
        if not path.startswith(PUBLIC_API):
            from . import auth
            user = auth.validate_session(self.conn, self._session_token())
            if user is None:
                self._json(401, {"error": "authentication required"})
                return
            # Act in the member's CURRENTLY-SELECTED workspace (their own unless
            # they switched to one they were added to). Scoping keys on this
            # owner_email, so reads/writes and event attribution all follow the
            # active workspace. Falls back to the member's own if access lapsed.
            models.set_actor(auth.active_workspace_for(self.conn, user))
            api.set_login_email(user["email"])

        if path == "/api/assistant/memory":
            self._json(200, api.assistant_memory(self.conn, user["id"], self.command, body))
            return

        chat = re.fullmatch(r"/api/assistant/threads(?:/([1-9][0-9]{0,17}))?", path)
        if chat:
            thread_id = int(chat[1]) if chat[1] else None
            self._json(200, nova.threads(self.conn, user["id"], self.command,
                                         thread_id, body))
            return
        chat = re.fullmatch(r"/api/assistant/requests/([A-Za-z0-9_-]{8,64})", path)
        if chat and self.command == "GET":
            self._json(200, nova.request_status(self.conn, user["id"], chat[1]))
            return
        chat = re.fullmatch(r"/api/assistant/proposals/([1-9][0-9]{0,17})", path)
        if chat and self.command == "GET":
            self._json(200, nova.proposal_review(self.conn, user["id"], int(chat[1])))
            return

        # ---- workspaces (own workspace + any you were added to) ----
        if path == "/api/workspaces" and self.command == "GET":
            from . import auth
            self._json(200, {
                "workspaces": auth.list_workspaces(self.conn, user["email"]),
                "active": auth.active_workspace_for(self.conn, user),
                "me": user["email"],
            })
            return
        if path == "/api/workspace/switch" and self.command == "POST":
            from . import auth
            try:
                active = auth.set_active_workspace(
                    self.conn, user["id"], user["email"], body.get("workspace") or "")
            except auth.AuthError as e:
                self._json(400, {"error": str(e)})
                return
            self._json(200, {"active": active})
            return
        if path == "/api/workspace/members" and self.command == "GET":
            from . import auth
            active = auth.active_workspace_for(self.conn, user)
            self._json(200, {
                "members": auth.list_workspace_members(self.conn, active),
                "workspace": active,
                "is_owner": active == user["email"],
            })
            return
        if path == "/api/workspace/members" and self.command == "POST":
            from . import auth
            active = auth.active_workspace_for(self.conn, user)
            if active != user["email"]:
                self._json(403, {"error": "only the workspace owner can add members"})
                return
            try:
                auth.add_workspace_member(self.conn, active,
                                          body.get("email") or "",
                                          body.get("role") or "member")
            except auth.AuthError as e:
                self._json(400, {"error": str(e)})
                return
            self._json(200, {"ok": True})
            return
        if path == "/api/workspace/members/remove" and self.command == "POST":
            from . import auth
            active = auth.active_workspace_for(self.conn, user)
            target = body.get("email") or ""
            # Owner removes anyone; a plain member may remove only themselves
            # (leave the workspace).
            if (active != user["email"]
                    and auth.verify.normalize(target) != auth.verify.normalize(user["email"])):
                self._json(403, {"error": "only the workspace owner can remove members"})
                return
            auth.remove_workspace_member(self.conn, active, target)
            self._json(200, {"ok": True})
            return

        # Special-cased routes that need extra path parts.
        m = re.match(r"^/api/messages/(?P<id>\d+)/(?P<action>approve|reject|restore|replied|bounced|schedule)$", path)
        if m and self.command == "POST":
            status, payload = api._message_action(self.conn, int(m["id"]),
                                                  m["action"], body)
            self._json(status, payload)
            return
        m = re.match(r"^/api/import/(?P<kind>contacts|companies)$", path)
        if m and self.command == "POST":
            status, payload = api.import_csv(self.conn, params, body, m["kind"])
            self._json(status, payload)
            return
        m = re.match(r"^/api/export/(?P<kind>contacts|companies)$", path)
        if m and self.command == "GET":
            status, payload = api.export_csv(self.conn, params, m["kind"])
            if params.get("download"):
                fname = payload["filename"]
                self._send(200, payload["csv"].encode("utf-8"), "text/csv; charset=utf-8",
                           {"Content-Disposition": f'attachment; filename="{fname}"'})
            else:
                self._json(status, payload)
            return
        # Member management (session already validated by the gate above).
        if path == "/api/members" and self.command == "GET":
            from . import auth
            # Per-account isolation: each member sees ONLY their own account,
            # never other registrants. Registration is self-serve (open signup),
            # so there is no shared team roster.
            me = auth.validate_session(self.conn, self._session_token())
            mine = [u for u in auth.list_users(self.conn)
                    if me and u["id"] == me["id"]]
            self._json(200, {"members": mine})
            return
        if path == "/api/members" and self.command == "POST":
            # Add a member WITHOUT changing the caller's session (unlike
            # /api/auth/register, which signs the browser in as the new
            # user — correct for self-signup, wrong for an admin add).
            from . import auth
            try:
                uid = auth.register(self.conn, body.get("email") or "",
                                    body.get("password") or "",
                                    body.get("display_name") or "")
            except auth.AuthError as e:
                self._json(400, {"error": str(e)})
                return
            self._json(200, {"id": uid})
            return
        m = re.match(r"^/api/members/(?P<id>\d+)$", path)
        if m and self.command == "DELETE":
            from . import auth
            me = auth.validate_session(self.conn, self._session_token())
            if not me or int(m["id"]) != me["id"]:
                self._json(404, {"error": "member not found"})
                return
            try:
                auth.delete_user(self.conn, int(m["id"]),
                                 acting_user_id=me["id"] if me else None)
            except auth.AuthError as e:
                self._json(400, {"error": str(e)})
                return
            self._json(200, {"ok": True})
            return
        if m and self.command == "GET":
            from . import auth
            me = auth.validate_session(self.conn, self._session_token())
            if not me or int(m["id"]) != me["id"]:
                self._json(404, {"error": "member not found"})
                return
            u = auth.get_user(self.conn, int(m["id"]))
            if not u:
                self._json(404, {"error": "member not found"})
                return
            self._json(200, {"member": u})
            return
        if m and self.command == "PUT":
            from . import auth
            me = auth.validate_session(self.conn, self._session_token())
            if not me or int(m["id"]) != me["id"]:
                self._json(404, {"error": "member not found"})
                return
            kwargs = {}
            if "display_name" in body:
                kwargs["display_name"] = body.get("display_name")
            if body.get("password"):
                kwargs["password"] = body.get("password")
            try:
                auth.update_user(self.conn, int(m["id"]), **kwargs)
            except auth.AuthError as e:
                self._json(400, {"error": str(e)})
                return
            self._json(200, {"ok": True})
            return
        m = re.match(r"^/api/members/(?P<id>\d+)/unlock$", path)
        if m and self.command == "POST":
            from . import auth
            me = auth.validate_session(self.conn, self._session_token())
            if not me or int(m["id"]) != me["id"]:
                self._json(404, {"error": "member not found"})
                return
            try:
                auth.unlock_user(self.conn, int(m["id"]))
            except auth.AuthError as e:
                self._json(404, {"error": str(e)})
                return
            self._json(200, {"ok": True})
            return

        m = re.match(r"^/api/reseed$", path)
        if m and self.command == "POST":
            # Non-destructive by design: seeds ONLY when every user-data
            # table is empty; otherwise the database is untouched.
            from . import seed as seedmod
            seeded = seedmod.seed_if_empty(self.conn)
            self._json(200, {
                "seeded": seeded,
                "note": ("Synthetic sample data created." if seeded else
                         "Skipped: existing data found. Sample data is only "
                         "loaded into an empty database; nothing was deleted "
                         "or overwritten."),
            })
            return

        for method, pattern, handler in ROUTES:
            if self.command != method:
                continue
            m = re.match(pattern, path)
            if not m:
                continue
            if handler is None:
                continue  # special-cased above
            kwargs = {k: int(v) for k, v in m.groupdict().items() if v is not None}
            status, payload = handler(self.conn, params, body, **kwargs)
            self._json(status, payload)
            return
        self._json(404, {"error": f"no route for {self.command} {path}"})

    # ---- static files (traversal-safe) -------------------------------------

    def _serve_static(self, path: str) -> None:
        if path == "/" or path == "":
            path = "/index.html"
        # Decode percent-escapes, then strip query remnants.
        rel = urllib.parse.unquote(path)
        candidate = (self.web_root / rel.lstrip("/")).resolve()
        root = self.web_root.resolve()
        # Strict containment: resolved file must be strictly inside web root.
        if root != candidate and root not in candidate.parents:
            self._json(403, {"error": "path outside web root"})
            return
        if not candidate.is_file():
            self._json(404, {"error": "not found"})
            return
        ctype = STATIC_TYPES.get(candidate.suffix.lower())
        if ctype is None:
            self._json(403, {"error": "file type not served"})
            return
        self._send(200, candidate.read_bytes(), ctype)

    # ---- HTTP verbs ---------------------------------------------------------

    def do_GET(self):
        self._dispatch()

    def do_HEAD(self):
        self._dispatch()

    def do_OPTIONS(self):
        self._dispatch()

    def do_POST(self):
        self._dispatch()

    def do_PUT(self):
        self._dispatch()

    def do_DELETE(self):
        self._dispatch()


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def serve(db_path=None, host: str = config.HOST, port: int = config.PORT):
    conn = db.connect(db_path)
    path = str(db_path if db_path is not None else config.DB_PATH)
    # Postgres already gives each thread its own; an in-memory database has only one.
    shared = path == ":memory:" or not isinstance(conn, db.sqlite3.Connection)
    handler = type("BoundHandler", (Handler,), {"conn": conn,
                                                "sqlite_path": None if shared else path,
                                                "web_root": config.WEB_DIR})
    httpd = Server((host, port), handler)
    print(f"* Outreach running at http://{host}:{port}  (loopback only; "
          f"Ctrl+C to stop)")
    print("* No email is sent by this app; dispatch is a labeled simulation.")
    return httpd


def main():
    config.ensure_dirs()
    conn = db.connect()  # ensures schema + migrations run
    # First run only: load the synthetic demo set into a completely empty
    # database. Any existing data is never touched (see seed.seed_if_empty).
    from . import seed as seedmod
    if seedmod.seed_if_empty(conn):
        print("* Loaded synthetic sample data into the empty database.")
    conn.close()
    httpd = serve()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n* stopped")


if __name__ == "__main__":
    main()
