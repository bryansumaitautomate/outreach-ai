"""Server tests: static serving, Host/Origin hardening, body limits, and
end-to-end API behavior including stored-XSS and CSV-injection handling.

Everything runs against a throwaway SQLite database inside a UNIQUE
directory that the test itself creates via tempfile.mkdtemp (guaranteed
not to pre-exist), so teardown can remove exactly that one directory and
nothing else. All data is synthetic; hostile strings live only in the
test database. No external network access.
"""
from __future__ import annotations

import http.client
import json
import shutil
import tempfile
import threading
import unittest
from unittest import mock
from pathlib import Path

from outreach import config, server as server_mod

HOSTILE_NAME = '<script>alert("xss")</script> & Co'
FORMULA = "=cmd|'/c calc'!A0"


class ServerTestBase(unittest.TestCase):
    def setUp(self):
        # Exclusively created, unique inside the workspace: mkdtemp fails if
        # the path exists, so this directory is ours alone and removing it
        # can never delete pre-existing files.
        self.tmp_dir = Path(tempfile.mkdtemp(prefix=".outreach-test-",
                                             dir=config.ROOT))
        self.db_path = self.tmp_dir / "test.db"
        self.httpd = server_mod.serve(db_path=self.db_path, port=0)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       daemon=True)
        self.thread.start()
        self.cookie = None
        if getattr(self, "AUTO_AUTH", True):
            self._auth_default()

    def _auth_default(self):
        """Register the first member account and keep its session cookie.
        The membership gate requires a session for all data endpoints."""
        status, body, headers, _ = self.post("/api/auth/register", {
            "email": "member@example.com", "password": "test-password-123",
            "display_name": "Test Member"})
        assert status == 200, f"auto-auth failed: {body}"
        self.cookie = self._cookie_from(headers)

    @staticmethod
    def _cookie_from(headers):
        set_cookie = headers.get("Set-Cookie", "")
        return set_cookie.split(";")[0] if set_cookie else None

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        # Close the handler's sqlite connection to release the DB file.
        try:
            self.httpd.RequestHandlerClass.conn.close()
        except Exception:
            pass
        # Remove ONLY the uniquely-created fixture directory. Guarded twice:
        # it must sit inside the project root and carry our prefix.
        if (self.tmp_dir.is_relative_to(config.ROOT)
                and self.tmp_dir.name.startswith(".outreach-test-")):
            shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def request(self, method, path, body=None, headers=None, host=None,
                want_raw=False):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            h = {"Content-Type": "application/json",
                 "Host": host or f"127.0.0.1:{self.port}"}
            if self.cookie is not None:
                h.setdefault("Cookie", self.cookie)
            h.update(headers or {})
            payload = None
            if body is not None:
                payload = body if isinstance(body, bytes) else json.dumps(body).encode()
            conn.request(method, path, body=payload, headers=h)
            resp = conn.getresponse()
            data = resp.read()
            ctype = resp.getheader("Content-Type") or ""
            if want_raw:
                return resp.status, data, dict(resp.getheaders()), ctype
            try:
                parsed = json.loads(data.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                parsed = None
            return resp.status, parsed, dict(resp.getheaders()), ctype
        finally:
            conn.close()

    def get(self, path, **kw):
        return self.request("GET", path, **kw)

    def post(self, path, body=None, **kw):
        return self.request("POST", path, body=body or {}, **kw)


class StaticServingTest(ServerTestBase):
    def test_index_served(self):
        status, raw, headers, ctype = self.get("/", want_raw=True)
        self.assertEqual(status, 200)
        self.assertIn("text/html", ctype)
        self.assertIn(b"Outreach", raw)

    def test_css_and_js_served(self):
        for path, marker in [("/css/app.css", b"--accent"),
                             ("/js/app.js", b"function navigate")]:
            status, raw, _, ctype = self.get(path, want_raw=True)
            self.assertEqual(status, 200, path)
            self.assertIn(marker, raw, path)

    def test_bgfx_assets_and_setting(self):
        status, raw, _, ctype = self.get("/js/bgfx.js", want_raw=True)
        self.assertEqual(status, 200)
        self.assertIn(b"window.BgFx", raw)
        self.assertIn(b"prefers-reduced-motion", raw)
        self.assertIn(b"nova-wbg", raw)
        status, html, _, _ = self.get("/", want_raw=True)
        self.assertEqual(status, 200)
        self.assertIn(b"/js/bgfx.js", html)
        status, js, _, _ = self.get("/js/new.js", want_raw=True)
        self.assertEqual(status, 200)
        self.assertIn(b'data-bgfx-set="off"', js)

    def test_nova_add_menu_assets(self):
        status, js, _, _ = self.get("/js/nova.js", want_raw=True)
        self.assertEqual(status, 200)
        self.assertIn(b'data-add="image"', js)
        self.assertIn(b'data-add="file"', js)
        self.assertIn(b'data-image-input accept="image/*"', js)
        self.assertIn(b'data-file-input', js)

    def test_traversal_plain_blocked(self):
        status, body, _, _ = self.get("/../outreach/schema.sql")
        self.assertIn(status, (400, 403), body)

    def test_traversal_encoded_blocked(self):
        status, body, _, _ = self.get("/%2e%2e/%2e%2e/outreach/schema.sql")
        self.assertIn(status, (400, 403), body)

    def test_traversal_backslash_blocked(self):
        status, body, _, _ = self.get("/..%5coutreach%5cschema.sql")
        self.assertIn(status, (400, 403, 404), body)

    def test_absolute_ish_path_blocked(self):
        status, body, _, _ = self.get("//etc/passwd")
        self.assertIn(status, (400, 403, 404), body)

    def test_unknown_extension_not_served(self):
        status, _, _, _ = self.get("/schema.sql")
        self.assertIn(status, (403, 404))

    def test_missing_file_404(self):
        status, _, _, _ = self.get("/nope.html")
        self.assertEqual(status, 404)

    def test_modal_initially_hidden_and_closable(self):
        """Regression: the shipped CSS must re-hide .modal-backdrop when
        [hidden] (author display:flex overrides the UA rule, which otherwise
        leaves a blank modal stuck over the app on first load), the modal
        element must ship with hidden, and the close/Escape paths must exist
        in app.js. Source-level guard: full DOM behavior needs a browser."""
        status, css, _, ctype = self.get("/css/app.css", want_raw=True)
        self.assertEqual(status, 200)
        self.assertIn(b".modal-backdrop[hidden]", css)
        self.assertIn(b"display: none", css)
        status, html, _, _ = self.get("/", want_raw=True)
        self.assertIn(b'id="modal" hidden', html)
        status, js, _, _ = self.get("/js/app.js", want_raw=True)
        self.assertIn(b'function closeModal()', js)
        self.assertIn(b'$("#modalClose").addEventListener', js)
        self.assertIn(b'if (e.key === "Escape") closeModal()', js)

    def test_detail_routes_and_review_action_wiring(self):
        """Regression: singular detail routes (#/company/<id>, #/contact/<id>)
        must be aliased to their list views (previously fell through to the
        dashboard), and review-card action handlers must bind the message id
        per card (previously ReferenceError 'mid' on Approve/Schedule/Skip).
        Source-level guard; behavioral checks live in ApiFlowTest."""
        status, js, _, _ = self.get("/js/app.js", want_raw=True)
        self.assertEqual(status, 200)
        self.assertIn(b"views.company = (el, arg) => views.companies(el, arg)", js)
        self.assertIn(b"views.contact = (el, arg) => views.contacts(el, arg)", js)
        self.assertIn(b"const mid = card.dataset.mid;", js)

    def test_review_actions_end_to_end(self):
        """Approve, Schedule, Edit-save, Skip and Bounce over the real HTTP
        API, with revision/recipient bindings and the approval gate: an
        unapproved draft cannot be scheduled (400) and stays in review;
        only eligible approved drafts dispatch; skipped is final."""
        self.post("/api/reseed")
        status, camps, _, _ = self.get("/api/campaigns")
        camp_id = camps["campaigns"][0]["id"]
        # Neutralize quiet hours so send assertions are clock-independent.
        status, _, _, _ = self.request(
            "PUT", f"/api/campaigns/{camp_id}",
            body={"quiet_start": "00:00", "quiet_end": "00:00"})
        self.assertEqual(status, 200)
        status, msgs, _, _ = self.get(
            f"/api/messages?status=pending_approval&campaign_id={camp_id}")
        pending = msgs["messages"]
        self.assertGreaterEqual(len(pending), 4)
        a, b, c, d = (m["id"] for m in pending[:4])
        a_email = pending[0]["email"]
        # Approve without bindings -> 400.
        status, _, _, _ = self.post(f"/api/messages/{a}/approve", {})
        self.assertEqual(status, 400)
        # Edit requires expected_revision; without it -> 400.
        status, _, _, _ = self.request(
            "PUT", f"/api/messages/{a}",
            body={"subject": "Edited subject", "body": "Edited body"})
        self.assertEqual(status, 400)
        # Correct edit: sticks, stays pending (editing != approving).
        status, _, _, _ = self.request(
            "PUT", f"/api/messages/{a}",
            body={"subject": "Edited subject", "body": "Edited body",
                  "expected_revision": 1})
        self.assertEqual(status, 200)
        status, m, _, _ = self.get(f"/api/messages/{a}")
        self.assertEqual(m["subject"], "Edited subject")
        self.assertEqual(m["status"], "pending_approval")
        self.assertEqual(m["revision"], 2)
        # Stale edit (revision 1 again) -> 409 refresh prompt.
        status, err, _, _ = self.request(
            "PUT", f"/api/messages/{a}",
            body={"subject": "x", "body": "y", "expected_revision": 1})
        self.assertEqual(status, 409)
        self.assertIn("refresh", err["error"].lower())
        # Approve with bindings (revision 2, seen recipient).
        status, _, _, _ = self.post(f"/api/messages/{a}/approve",
            body={"expected_revision": 2, "expected_recipient": a_email})
        self.assertEqual(status, 200)
        # Schedule the unapproved draft b -> 400, stays in review.
        status, err, _, _ = self.post(f"/api/messages/{b}/schedule", {})
        self.assertEqual(status, 400)
        status, b0, _, _ = self.get(f"/api/messages/{b}")
        self.assertEqual(b0["status"], "pending_approval")
        # Approve b, then schedule with its revision -> 200; the future
        # schedule holds it during dispatch.
        status, _, _, _ = self.post(f"/api/messages/{b}/approve",
            body={"expected_revision": 1, "expected_recipient": b0["email"]})
        self.assertEqual(status, 200)
        status, _, _, _ = self.post(f"/api/messages/{b}/schedule",
            body={"expected_revision": 1})
        self.assertEqual(status, 200)
        # Skip c.
        status, _, _, _ = self.post(f"/api/messages/{c}/reject", {})
        self.assertEqual(status, 200)
        status, c_after, _, _ = self.get(f"/api/messages/{c}")
        self.assertEqual(c_after["status"], "skipped")  # skip is final
        # Dispatch pass: a is sent; b held (future schedule); c stays skipped.
        status, sim, _, _ = self.post(f"/api/campaigns/{camp_id}/simulate-send", {})
        self.assertEqual(status, 200)
        status, a_after, _, _ = self.get(f"/api/messages/{a}")
        self.assertEqual(a_after["status"], "sent")
        self.assertEqual(a_after["approved_recipient"], a_email)
        status, b_after, _, _ = self.get(f"/api/messages/{b}")
        self.assertEqual(b_after["status"], "scheduled")  # future -> held
        # Stale approve (old revision) -> 409.
        status, err, _, _ = self.post(f"/api/messages/{d}/approve",
            body={"expected_revision": 99, "expected_recipient": pending[3]["email"]})
        self.assertEqual(status, 409)
        # Bounce flow: approve+dispatch d, bounce it -> suppression added,
        # status bounced.
        self.post(f"/api/messages/{d}/approve",
                  body={"expected_revision": 1,
                        "expected_recipient": pending[3]["email"]})
        self.post(f"/api/campaigns/{camp_id}/simulate-send", {})
        status, _, _, _ = self.post(f"/api/messages/{d}/bounced", {})
        self.assertEqual(status, 200)
        status, d_after, _, _ = self.get(f"/api/messages/{d}")
        self.assertEqual(d_after["status"], "bounced")
        status, sups, _, _ = self.get("/api/suppressions")
        self.assertTrue(any(s["reason"] == "bounce" for s in sups["suppressions"]))

    def test_evidence_hold_classification(self):
        """Null, blank and whitespace evidence on approved rows must be HELD
        by the dispatch pass (fail-closed, status untouched), and a recipient
        change after approval holds the draft as recipient_changed — while
        genuinely approved rows dispatch. Bad-evidence approved rows are
        synthesized directly in the throwaway fixture DB (the API itself
        can never produce them)."""
        self.post("/api/reseed")
        status, camps, _, _ = self.get("/api/campaigns")
        camp_id = camps["campaigns"][0]["id"]
        status, _, _, _ = self.request(
            "PUT", f"/api/campaigns/{camp_id}",
            body={"quiet_start": "00:00", "quiet_end": "00:00"})
        self.assertEqual(status, 200)
        status, msgs, _, _ = self.get(
            f"/api/messages?status=pending_approval&campaign_id={camp_id}")
        pending = msgs["messages"]
        self.assertGreaterEqual(len(pending), 6)
        ids = [m["id"] for m in pending[:6]]
        emails = {m["id"]: m["email"] for m in pending[:6]}
        # Approve two genuinely through the API.
        for mid in ids[:2]:
            status, _, _, _ = self.post(f"/api/messages/{mid}/approve",
                body={"expected_revision": 1, "expected_recipient": emails[mid]})
            self.assertEqual(status, 200)
        # Synthesize evidence-corrupt APPROVED rows directly (legacy shape).
        import sqlite3 as _sq
        db = _sq.connect(self.db_path)
        try:
            db.execute("UPDATE messages SET status='approved', "
                       "approved_at=NULL, approved_recipient=NULL WHERE id=?",
                       (ids[2],))
            db.execute("UPDATE messages SET status='approved', "
                       "approved_at='', approved_recipient=NULL WHERE id=?",
                       (ids[3],))
            db.execute("UPDATE messages SET status='approved', "
                       "approved_at=?, approved_recipient=NULL WHERE id=?",
                       ("  \t\n ", ids[4]))
            db.commit()
        finally:
            db.close()
        # Pass 1: only the two genuine approvals dispatch; the three
        # bad-evidence approved rows are held and LEFT UNCHANGED.
        status, sim, _, _ = self.post(f"/api/campaigns/{camp_id}/simulate-send", {})
        self.assertEqual(status, 200)
        self.assertEqual(sim["sent"], 2)
        self.assertGreaterEqual(sim["held"].get("not_approved", 0), 3)
        for mid in ids[2:5]:
            status, m, _, _ = self.get(f"/api/messages/{mid}")
            self.assertEqual(m["status"], "approved")  # held, not dispatched
        # Approve a fresh draft, then change its contact's address: the
        # binding no longer matches, so the pass holds it (recipient_changed)
        # instead of sending to the new address.
        status, _, _, _ = self.post(f"/api/messages/{ids[5]}/approve",
            body={"expected_revision": 1, "expected_recipient": emails[ids[5]]})
        self.assertEqual(status, 200)
        db = _sq.connect(self.db_path)
        try:
            db.execute("UPDATE contacts SET email='moved@nowhere.example' "
                       "WHERE email=?", (emails[ids[5]],))
            db.commit()
        finally:
            db.close()
        status, sim, _, _ = self.post(f"/api/campaigns/{camp_id}/simulate-send", {})
        self.assertEqual(status, 200)
        self.assertEqual(sim["sent"], 0)
        self.assertGreaterEqual(sim["held"].get("recipient_changed", 0), 1)
        status, m, _, _ = self.get(f"/api/messages/{ids[5]}")
        self.assertEqual(m["status"], "approved")  # held, unchanged

    def test_head_request(self):
        status, raw, headers, _ = self.request("HEAD", "/", want_raw=True)
        self.assertEqual(status, 200)
        self.assertEqual(raw, b"")
        # Content-Length matches what a GET would return.
        status2, raw2, _, _ = self.get("/", want_raw=True)
        self.assertEqual(int(headers["Content-Length"]), len(raw2))


class LegalPagesTest(ServerTestBase):
    """The public Terms and Privacy pages, reachable without a session.
    Their clean addresses are exact aliases only, so traversal protection and
    the API auth gate stay exactly as before."""

    AUTO_AUTH = False

    PAGES = [
        ("/terms", "/privacy", b"<h1>Terms and Conditions</h1>"),
        ("/terms/", "/privacy", b"<h1>Terms and Conditions</h1>"),
        ("/privacy", "/terms", b"<h1>Privacy Policy</h1>"),
        ("/privacy/", "/terms", b"<h1>Privacy Policy</h1>"),
    ]

    def test_legal_pages_served_without_signin(self):
        for path, other, heading in self.PAGES:
            status, raw, _, ctype = self.get(path, want_raw=True)
            self.assertEqual(status, 200, path)
            self.assertIn("text/html", ctype, path)
            self.assertIn(heading, raw, path)
            self.assertIn(b'lang="en"', raw, path)
            self.assertIn(b'name="viewport"', raw, path)
            self.assertIn(b"Last updated: 26 December 2026", raw, path)
            self.assertIn(b'href="/css/legal.css"', raw, path)
            self.assertIn(b'src="/js/legal.js"', raw, path)
            self.assertIn(f'href="{other}"'.encode(), raw, path)
            self.assertIn(b'<a class="legal-back" href="/">Back to Outreach</a>', raw, path)
            # No inline scripts or handlers; no email address or mailto link.
            self.assertNotIn(b"<script>", raw, path)
            self.assertNotIn(b" onclick=", raw.lower(), path)
            self.assertNotIn(b"mailto:", raw.lower(), path)
            self.assertNotIn(b"@", raw, path)

    def test_legal_pages_head_works(self):
        for path, _, _ in self.PAGES:
            status, raw, headers, ctype = self.request(
                "HEAD", path, want_raw=True)
            self.assertEqual(status, 200, path)
            self.assertEqual(raw, b"", path)
            self.assertIn("text/html", ctype, path)
            self.assertGreater(int(headers.get("Content-Length") or 0), 0, path)

    def test_private_apis_still_need_signin(self):
        for path in ("/api/companies", "/api/contacts", "/api/dashboard",
                     "/api/mailboxes", "/api/assistant/threads", "/api/ai/key"):
            status, body, _, _ = self.get(path)
            self.assertEqual(status, 401, path)
            self.assertIn("authentication", body["error"], path)

    def test_traversal_still_refused(self):
        for path in (
            "/terms/../../outreach/server.py",
            "/privacy/../../outreach/server.py",
            "/terms/%2e%2e/%2e%2e/outreach/server.py",
            "/privacy/%2e%2e/%2e%2e/outreach/server.py",
            "/%2e%2e/%2e%2e/outreach/server.py",
            "/terms/..%2f..%2foutreach%2fserver.py",
            "/privacy/%2e%2e%5coutreach%5cserver.py",
        ):
            status, raw, _, _ = self.get(path, want_raw=True)
            self.assertIn(status, (400, 403, 404), path)
            self.assertNotIn(b"ThreadingHTTPServer", raw, path)

    def test_legal_links_and_assets_present(self):
        status, css, _, _ = self.get("/css/legal.css", want_raw=True)
        self.assertEqual(status, 200)
        self.assertIn(b"prefers-color-scheme", css)
        self.assertIn(b"[data-theme=\"dark\"]", css)
        status, js, _, _ = self.get("/js/legal.js", want_raw=True)
        self.assertEqual(status, 200)
        self.assertIn(b'localStorage.getItem("outreach.ui.lasttheme")', js)
        self.assertIn(b"setAttribute(\"data-theme\"", js)
        status, appjs, _, _ = self.get("/js/app.js", want_raw=True)
        self.assertEqual(status, 200)
        self.assertIn(b'By creating an account, you agree to the', appjs)
        self.assertIn(b'<p class="login-legal">', appjs)
        self.assertIn(b'href="/terms" target="_blank" rel="noopener noreferrer"', appjs)
        self.assertIn(b'href="/privacy" target="_blank" rel="noopener noreferrer"', appjs)
        status, appcss, _, _ = self.get("/css/app.css", want_raw=True)
        self.assertEqual(status, 200)
        self.assertIn(b".login-legal", appcss)
        self.assertIn(b".login-terms", appcss)
        status, newjs, _, _ = self.get("/js/new.js", want_raw=True)
        self.assertEqual(status, 200)
        self.assertIn(b'<div class="nav-legal">', newjs)
        self.assertIn(b'href="/terms" target="_blank" rel="noopener noreferrer"', newjs)
        self.assertIn(b'href="/privacy" target="_blank" rel="noopener noreferrer"', newjs)
        self.assertIn(b'"Sent (simulated)"', newjs)
        status, newcss, _, _ = self.get("/css/new.css", want_raw=True)
        self.assertEqual(status, 200)
        self.assertIn(b".nav-legal", newcss)
        status, updates, _, _ = self.get("/js/updates.js", want_raw=True)
        self.assertEqual(status, 200)
        self.assertIn(b'id: "2026-12-26c"', updates)
        self.assertIn(b"Terms and Conditions and a Privacy Policy", updates)


class HostOriginHardeningTest(ServerTestBase):
    def test_get_with_untrusted_host_rejected(self):
        status, body, _, _ = self.get("/", host=f"evil.example:{self.port}")
        self.assertEqual(status, 400)
        self.assertIn("Host", body["error"])

    def test_get_without_host_rejected(self):
        status, body, _, _ = self.request("GET", "/", headers={"Host": ""})
        self.assertEqual(status, 400)

    def test_post_with_mismatched_origin_rejected(self):
        status, body, _, _ = self.post(
            "/api/companies", {"name": "X"},
            headers={"Origin": "http://evil.example"})
        self.assertEqual(status, 403)

    def test_post_with_origin_and_untrusted_host_rejected(self):
        status, _, _, _ = self.post(
            "/api/companies", {"name": "X"},
            host=f"attacker.example:{self.port}",
            headers={"Origin": f"http://127.0.0.1:{self.port}"})
        self.assertEqual(status, 400)

    def test_post_without_origin_valid_host_ok(self):
        status, body, _, _ = self.post("/api/companies", {"name": "Loop Co"})
        self.assertEqual(status, 200)
        self.assertTrue(body.get("id"))

    def test_post_with_matching_loopback_origin_ok(self):
        status, _, _, _ = self.post(
            "/api/companies", {"name": "Orig Co"},
            headers={"Origin": f"http://127.0.0.1:{self.port}"})
        self.assertEqual(status, 200)

    def test_post_with_localhost_origin_ok(self):
        status, _, _, _ = self.post(
            "/api/companies", {"name": "Local Co"},
            headers={"Origin": f"http://localhost:{self.port}"})
        self.assertEqual(status, 200)

    def test_delete_with_foreign_origin_rejected(self):
        cid = self.post("/api/companies", {"name": "Keep Co"})[1]["id"]
        status, _, _, _ = self.request(
            "DELETE", f"/api/companies/{cid}",
            headers={"Origin": "http://evil.example"})
        self.assertEqual(status, 403)


class BodyLimitTest(ServerTestBase):
    def test_oversized_body_413(self):
        big = {"name": "x" * (1024 * 1024 + 100)}
        status, body, _, _ = self.post("/api/companies", big)
        self.assertEqual(status, 413)

    def test_two_mb_threads_body_accepted_signed_in(self):
        body = {"workspace": "member@example.com", "text": "show my memories",
                "padding": "x" * 2_000_000}
        self.assertGreater(len(json.dumps(body).encode()), 1_048_576)
        status, out, _, _ = self.post("/api/assistant/threads", body)
        self.assertEqual(status, 200, out)
        self.assertIn("memories", json.dumps(out).lower())

    def test_two_mb_threads_body_refused_413_signed_out(self):
        self.cookie = None
        body = {"workspace": "member@example.com", "text": "hi",
                "padding": "x" * 2_000_000}
        status, out, _, _ = self.post("/api/assistant/threads", body)
        self.assertEqual(status, 413, out)
        self.assertIn("1024 KiB", out["error"])
        self.assertEqual(self.get("/api/meta")[0], 200)

    def test_two_mb_body_refused_413_on_other_route(self):
        body = {"name": "x" * 2_000_000}
        status, out, _, _ = self.post("/api/companies", body)
        self.assertEqual(status, 413, out)
        self.assertIn("1024 KiB", out["error"])
        self.assertEqual(self.get("/api/lists")[0], 200)

    def test_wrong_content_type_415(self):
        status, _, _, _ = self.request(
            "POST", "/api/companies", body=b"name=Nope",
            headers={"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(status, 415)

    def test_invalid_json_400(self):
        status, _, _, _ = self.request(
            "POST", "/api/companies", body=b"{not json",
            headers={"Content-Type": "application/json"})
        self.assertEqual(status, 400)

    def test_non_object_json_400(self):
        status, _, _, _ = self.request(
            "POST", "/api/companies", body=b"[1,2,3]",
            headers={"Content-Type": "application/json"})
        self.assertEqual(status, 400)


class ApiFlowTest(ServerTestBase):
    def test_seeded_empty_db_via_reseed(self):
        status, body, _, _ = self.post("/api/reseed")
        self.assertEqual(status, 200)
        self.assertTrue(body["seeded"])
        # Second call must refuse (data exists) and change nothing.
        status, body2, _, _ = self.post("/api/reseed")
        self.assertFalse(body2["seeded"])
        self.assertIn("Skipped", body2["note"])

    def test_contact_list_routes(self):
        # Create two contacts.
        _, c1, _, _ = self.post("/api/contacts", {"first_name": "Al", "email": "al@x.io"})
        _, c2, _, _ = self.post("/api/contacts", {"first_name": "Bo", "email": "bo@x.io"})
        # Create a list seeded with one contact.
        status, lst, _, _ = self.post("/api/lists", {"name": "VIPs", "contact_ids": [c1["id"]]})
        self.assertEqual(status, 200)
        self.assertEqual(lst["added"], 1)
        lid = lst["id"]
        # Add the second.
        status, r, _, _ = self.post(f"/api/lists/{lid}/contacts", {"contact_ids": [c2["id"]]})
        self.assertEqual(status, 200)
        self.assertEqual(r["added"], 1)
        # List shows the count.
        _, ls, _, _ = self.get("/api/lists")
        self.assertEqual(ls["lists"][0]["member_count"], 2)
        # Filter contacts by the list.
        _, cl, _, _ = self.get(f"/api/contacts?list_id={lid}")
        self.assertEqual(len(cl["contacts"]), 2)
        # Remove one, then delete the list.
        status, _, _, _ = self.request("DELETE", f"/api/lists/{lid}/contacts/{c1['id']}")
        self.assertEqual(status, 200)
        _, cl, _, _ = self.get(f"/api/contacts?list_id={lid}")
        self.assertEqual(len(cl["contacts"]), 1)
        status, _, _, _ = self.request("DELETE", f"/api/lists/{lid}")
        self.assertEqual(status, 200)
        _, ls, _, _ = self.get("/api/lists")
        self.assertEqual(ls["lists"], [])

    def test_company_crud_and_filters(self):
        self.post("/api/reseed")
        status, body, _, _ = self.get("/api/companies?q=Northwind")
        self.assertEqual(status, 200)
        self.assertTrue(any("Northwind" in c["name"] for c in body["companies"]))

    def test_stored_xss_stays_data_in_json(self):
        """Hostile name is stored verbatim and served as JSON — never as HTML."""
        status, body, headers, ctype = self.post(
            "/api/companies", {"name": HOSTILE_NAME, "domain": "hostile.example"})
        self.assertEqual(status, 200)
        cid = body["id"]
        status, body, headers, ctype = self.get(f"/api/companies/{cid}")
        self.assertEqual(status, 200)
        self.assertEqual(body["name"], HOSTILE_NAME)  # verbatim data
        self.assertIn("application/json", ctype)
        # The dashboard HTML shell itself contains no user data.
        status, raw, _, ctype = self.get("/", want_raw=True)
        self.assertEqual(status, 200)
        self.assertIn("text/html", ctype)
        self.assertNotIn(HOSTILE_NAME.encode(), raw)

    def test_csv_export_sanitized_after_hostile_import(self):
        csv_text = ("name,domain\n"
                    f"{HOSTILE_NAME},hostile.example\n"
                    f"{FORMULA} Co,formula.example\n")
        status, r, _, _ = self.post("/api/import/companies", {"csv": csv_text})
        self.assertEqual(status, 200)
        self.assertEqual(r["created"], 2)
        status, body, _, _ = self.get("/api/export/companies")
        self.assertEqual(status, 200)
        # Formula-prefixed cells are escaped with a leading apostrophe.
        self.assertIn(f"'{FORMULA} Co", body["csv"])
        # The <script> cell does not start with a formula character, so it is
        # NOT apostrophe-escaped — but it IS quoted by the CSV writer and
        # stored verbatim (data, not markup):
        self.assertIn('<script>alert(""xss"")</script> & Co', body["csv"])
        # Sweep: no exported line may begin with a live formula character.
        self.assertFalse(any(
            line.startswith(("=", "+", "@")) for line in body["csv"].splitlines()[1:]))

    def test_csv_download_endpoint(self):
        self.post("/api/reseed")
        status, raw, headers, ctype = self.get("/api/export/contacts?download=1")
        self.assertEqual(status, 200)
        self.assertIn("text/csv", ctype)
        self.assertIn("attachment", headers.get("Content-Disposition", ""))

    def test_input_limit_company_name_400(self):
        status, body, _, _ = self.post("/api/companies", {"name": "x" * 300})
        self.assertEqual(status, 400)

    def test_invalid_email_400(self):
        status, _, _, _ = self.post(
            "/api/contacts", {"first_name": "Bad", "email": "not-an-email"})
        self.assertEqual(status, 400)

    def test_reverify_mx_marks_dead_domain_invalid(self):
        """When DNS says the domain is undeliverable, re-check persists the
        contact as invalid and reports the MX finding (DNS mocked)."""
        from outreach import dns_checks
        status, c, _, _ = self.post(
            "/api/contacts", {"first_name": "Mx", "email": "p@syntaxok.example"})
        self.assertEqual(status, 200, c)
        cid = c["id"]
        saved_avail, saved_check = dns_checks.available, dns_checks.check_email
        dns_checks.available = lambda: True
        dns_checks.check_email = lambda e, timeout=5.0: {
            "checked": True, "status": "undeliverable", "reason": "nxdomain", "mx": []}
        try:
            st, r, _, _ = self.post(f"/api/contacts/{cid}/reverify", {})
        finally:
            dns_checks.available, dns_checks.check_email = saved_avail, saved_check
        self.assertEqual(st, 200, r)
        self.assertEqual(r["status"], "invalid")
        self.assertEqual(r["deliverability"], "undeliverable")

    def test_import_limits_enforced(self):
        csv_text = "first_name,email\n" + "".join(
            f"U{i},u{i}@x.example\n" for i in range(6000))  # > MAX_CSV_ROWS
        status, r, _, _ = self.post("/api/import/contacts", {"csv": csv_text})
        self.assertEqual(status, 200)
        self.assertEqual(r["created"], 5000)
        self.assertTrue(any("row limit" in w for w in r["warnings"]))

    def test_full_outreach_flow_end_to_end(self):
        """Import -> campaign -> generate -> approve -> simulate -> dashboard."""
        self.post("/api/import/companies", {"csv": "name,domain\nFlow Co,flow.example\n"})
        status, imp, _, _ = self.post(
            "/api/import/contacts",
            {"csv": "first_name,last_name,title,email,company_name\n"
                    "Flow,Person,Ops Manager,flow.person@flow.example,Flow Co\n"})
        self.assertEqual(status, 200)
        # Zero-length quiet window keeps the send assertion deterministic.
        status, camp, _, _ = self.post("/api/campaigns",
                                       {"name": "Flow camp",
                                        "quiet_start": "00:00", "quiet_end": "00:00"})
        cid = camp["id"]
        status, _, _, _ = self.request(
            "PUT", f"/api/campaigns/{cid}",
            body={"steps": [{"wait_days": 0, "subject": "Hi {{first_name}}",
                             "body": "Check {{company}}"}]})
        self.assertEqual(status, 200)
        status, gen, _, _ = self.post(f"/api/campaigns/{cid}/generate", {})
        self.assertEqual(status, 200)
        self.assertEqual(gen["created"], 1)
        status, msgs, _, _ = self.get(f"/api/messages?status=pending_approval&campaign_id={cid}")
        self.assertEqual(len(msgs["messages"]), 1)
        draft = msgs["messages"][0]
        status, _, _, _ = self.post(f"/api/messages/{draft['id']}/approve",
            body={"expected_revision": draft["revision"],
                  "expected_recipient": draft["email"]})
        self.assertEqual(status, 200)
        status, sim, _, _ = self.post(f"/api/campaigns/{cid}/simulate-send", {})
        self.assertEqual(status, 200)
        self.assertEqual(sim["sent"], 1)
        self.assertIn("SIMULATION ONLY", sim["note"])
        status, dash, _, _ = self.get("/api/dashboard")
        self.assertEqual(dash["metrics"]["funnel"]["sent"], 1)

    def test_suppression_blocks_generation(self):
        """A domain suppression blocks draft generation for that company's
        contacts. Targeted at a company whose contacts have no seeded
        drafts yet (seed drafts the first 24 contacts only; already-drafted
        contacts would be skipped as already_exists instead)."""
        self.post("/api/reseed")
        # Find a company none of whose contacts have a draft yet.
        status, msgs, _, _ = self.get("/api/messages?campaign_id="
                                      + str(self.get("/api/campaigns")[1]["campaigns"][0]["id"]))
        drafted = {m["contact_id"] for m in msgs["messages"]}
        status, contacts, _, _ = self.get("/api/contacts")
        target = None
        by_company: dict[int, set[int]] = {}
        for c in contacts["contacts"]:
            by_company.setdefault(c["company_id"], set()).add(c["id"])
        for company_id, cids in by_company.items():
            if company_id and not (cids & drafted):
                target = company_id
                break
        self.assertIsNotNone(target, "expected an undrafted company in seed data")
        status, co, _, _ = self.get(f"/api/companies/{target}")
        self.assertEqual(status, 200)
        # Suppress the company's actual domain, then generate.
        status, _, _, _ = self.post(
            "/api/suppressions", {"domain": co["domain"], "reason": "opt_out"})
        self.assertEqual(status, 200)
        camp_id = self.get("/api/campaigns")[1]["campaigns"][0]["id"]
        status, gen, _, _ = self.post(f"/api/campaigns/{camp_id}/generate", {})
        self.assertEqual(status, 200)
        suppressed_ids = {s["contact_id"] for s in gen["skipped"]
                          if s["reason"] == "suppressed"}
        self.assertTrue(suppressed_ids)
        # Every contact of the suppressed company was skipped.
        self.assertTrue(by_company[target] <= suppressed_ids)

    def test_unknown_route_404(self):
        status, _, _, _ = self.get("/api/definitely-not-a-route")
        self.assertEqual(status, 404)

    def test_meta_disclaimers(self):
        status, body, _, _ = self.get("/api/meta")
        self.assertEqual(status, 200)
        self.assertIn("simulation", body["disclaimers"]["sending"].lower())
        self.assertIn("not", body["disclaimers"]["verification"].lower())


class AuthAndDomainTest(ServerTestBase):
    """Membership login + sending-domain flows on a fresh server (no
    auto-auth): 401 gating, first-account setup, cookie flags, members-only
    registration, login lockout, logout, and the domain guidance API."""

    AUTO_AUTH = False

    def test_membership_flow(self):
        # Unauthenticated data access is refused...
        status, body, _, _ = self.get("/api/companies")
        self.assertEqual(status, 401)
        self.assertIn("authentication", body["error"])
        status, _, _, _ = self.post("/api/reseed", {})
        self.assertEqual(status, 401)
        # ...while the shell and auth endpoints stay reachable.
        status, _, _, ctype = self.get("/", want_raw=True)
        self.assertEqual(status, 200)
        self.assertIn("text/html", ctype)
        status, st, _, _ = self.get("/api/auth/status")
        self.assertEqual((status, st["has_users"]), (200, False))
        # First account is created open; the cookie is HttpOnly + Strict.
        status, body, headers, _ = self.post("/api/auth/register", {
            "email": "Owner@example.com", "password": "long-enough-pass-1",
            "display_name": "Owner"})
        self.assertEqual(status, 200)
        self.assertEqual(body["user"]["email"], "owner@example.com")
        set_cookie = headers.get("Set-Cookie", "")
        self.assertIn("HttpOnly", set_cookie)
        self.assertIn("SameSite=Strict", set_cookie)
        self.cookie = self._cookie_from(headers)
        status, me, _, _ = self.get("/api/auth/me")
        self.assertEqual((status, me["user"]["display_name"]), (200, "Owner"))
        # Now data endpoints work, and further members need a session.
        status, _, _, _ = self.get("/api/companies")
        self.assertEqual(status, 200)
        self.cookie = None
        status, err, _, _ = self.post("/api/auth/register", {
            "email": "second@example.com", "password": "long-enough-pass-2"})
        self.assertEqual(status, 400)
        self.assertIn("members", err["error"])
        # ...but a signed-in member can add one.
        status, body, headers, _ = self.post("/api/auth/login", {
            "email": "owner@example.com", "password": "long-enough-pass-1"})
        self.assertEqual(status, 200)
        self.cookie = self._cookie_from(headers)
        status, _, _, _ = self.post("/api/auth/register", {
            "email": "second@example.com", "password": "long-enough-pass-2"})
        self.assertEqual(status, 200)
        # Bad credentials are generic; the 5th failure locks (429).
        self.cookie = None
        for _ in range(4):
            status, err, _, _ = self.post("/api/auth/login", {
                "email": "second@example.com", "password": "wrong-password-x"})
            self.assertEqual(status, 401)
            self.assertEqual(err["error"], "invalid email or password")
        status, err, _, _ = self.post("/api/auth/login", {
            "email": "second@example.com", "password": "wrong-password-x"})
        self.assertEqual(status, 429)
        self.assertIn("locked", err["error"])
        status, err, _, _ = self.post("/api/auth/login", {
            "email": "second@example.com", "password": "long-enough-pass-2"})
        self.assertEqual(status, 429)
        self.assertIn("locked", err["error"])
        # Unknown accounts give the same generic error (no enumeration).
        status, err, _, _ = self.post("/api/auth/login", {
            "email": "ghost@example.com", "password": "whatever-pass-xx"})
        self.assertEqual((status, err["error"]),
                         (401, "invalid email or password"))
        # Logout kills the session server-side and clears the cookie.
        status, body, headers, _ = self.post("/api/auth/login", {
            "email": "owner@example.com", "password": "long-enough-pass-1"})
        self.cookie = self._cookie_from(headers)
        status, _, headers, _ = self.post("/api/auth/logout", {})
        self.assertEqual(status, 200)
        self.assertIn("Max-Age=0", headers.get("Set-Cookie", ""))
        old_cookie = self.cookie
        self.cookie = old_cookie
        status, _, _, _ = self.get("/api/auth/me")
        self.assertEqual(status, 401)   # server-side session is gone
        self.cookie = None

    def test_senders_endpoint_lists_ready_from_addresses(self):
        import sqlite3 as _sq
        _, _, headers, _ = self.post("/api/auth/register", {
            "email": "sender-owner@example.com", "password": "long-enough-pass-1"})
        self.cookie = self._cookie_from(headers)
        # No verified mailbox or domain yet → empty senders, empty domains.
        status, body, _, _ = self.get("/api/senders")
        self.assertEqual(status, 200)
        self.assertEqual(body, {"senders": [], "domains": []})
        # Add a sending domain, then mark it verified with a default From.
        self.post("/api/domains", {"domain": "acme.com", "role": "sending"})
        db = _sq.connect(self.db_path)
        try:
            db.execute("UPDATE sending_domains SET verified_at='2026-01-01', "
                       "from_email='hi@acme.com', from_name='Acme' "
                       "WHERE domain='acme.com'")
            db.commit()
        finally:
            db.close()
        status, body, _, _ = self.get("/api/senders")
        self.assertEqual(status, 200)
        self.assertEqual([s["email"] for s in body["senders"]], ["hi@acme.com"])
        self.assertEqual(body["senders"][0]["name"], "Acme")
        dom = next(d for d in body["domains"] if d["domain"] == "acme.com")
        self.assertTrue(dom["verified"])
        # Another member doesn't see this owner's senders.
        _, _, headers2, _ = self.post("/api/auth/register", {
            "email": "other-owner@example.com", "password": "long-enough-pass-1"})
        self.cookie = self._cookie_from(headers2)
        self.assertEqual(self.get("/api/senders")[1], {"senders": [], "domains": []})

    @mock.patch("outreach.dns_checks.available", lambda: False)   # no real lookups
    def test_sending_domain_flow(self):
        status, _, headers, _ = self.post("/api/auth/register", {
            "email": "owner2@example.com", "password": "long-enough-pass-1"})
        self.cookie = self._cookie_from(headers)
        # Save domains; hostile/bogus values are rejected, never stored.
        status, _, _, _ = self.post("/api/domains", {
            "domain": "Example.COM.", "role": "sending"})
        self.assertEqual(status, 200)
        status, err, _, _ = self.post("/api/domains", {
            "domain": "<script>alert(1)</script>", "role": "sending"})
        self.assertEqual(status, 400)
        status, err, _, _ = self.post("/api/domains", {
            "domain": "https://x.example/a", "role": "sending"})
        self.assertEqual(status, 400)
        status, err, _, _ = self.post("/api/domains", {
            "domain": "dup.example", "role": "weird"})
        self.assertEqual(status, 400)
        status, err, _, _ = self.post("/api/domains", {
            "domain": "example.com", "role": "email"})
        self.assertEqual(status, 400)   # duplicate after normalization
        status, d, _, _ = self.get("/api/domains")
        self.assertEqual([x["domain"] for x in d["domains"]], ["example.com"])
        # Record guidance: shapes, warnings, honest notice.
        status, rec, _, _ = self.get("/api/domain-records?domain=example.com"
                                     + "&rua=reports%40example.com"
                                     + "&provider=sendgrid")
        self.assertEqual(status, 200)
        self.assertIn("v=spf1 include:sendgrid.net -all", rec["records"]["spf"]["value"])
        self.assertIn("rua=mailto:reports@example.com", rec["records"]["dmarc"]["value"])
        self.assertIn("_domainkey.example.com", rec["records"]["dkim"]["record"])
        self.assertFalse(rec["records"]["spf"]["warnings"])
        self.assertTrue(rec["records"]["dkim"]["warnings"])
        self.assertIn("NO DNS lookups", rec["notice"])
        # Bare SPF (no provider) carries the do-not-publish warning.
        status, rec2, _, _ = self.get("/api/domain-records?domain=example.com")
        self.assertTrue(rec2["records"]["spf"]["warnings"])
        # Hostile params are rejected, never interpolated into records.
        for bad in ("domain=%3Cscript%3Ealert(1)%3C%2Fscript%3E",
                    "domain=x.example&rua=not-an-email",
                    "domain=x.example&provider=dropbear"):
            status, _, _, _ = self.get("/api/domain-records?" + bad)
            self.assertEqual(status, 400, bad)
        # Remove works; unauthenticated domain access is gated.
        did = d["domains"][0]["id"]
        status, _, _, _ = self.request("DELETE", f"/api/domains/{did}")
        self.assertEqual(status, 200)
        status, d2, _, _ = self.get("/api/domains")
        self.assertEqual(d2["domains"], [])
        self.cookie = None
        status, _, _, _ = self.get("/api/domains")
        self.assertEqual(status, 401)


class PreviewAndAttributionApiTest(ServerTestBase):
    """The read-only preview endpoint renders an offer, and member actions
    are attributed to the signed-in member in the events feed."""

    def test_preview_endpoint_and_event_attribution(self):
        self.post("/api/reseed")
        status, camps, _, _ = self.get("/api/campaigns")
        self.assertEqual(status, 200)
        camp_id = camps["campaigns"][0]["id"]

        # Preview is read-only and returns the rendered offer.
        status, prev, _, _ = self.get(f"/api/campaigns/{camp_id}/preview")
        self.assertEqual(status, 200)
        for key in ("subject", "body", "to_email", "missing_tokens"):
            self.assertIn(key, prev)

        # Generate drafts, then skip one; the skip event is attributed.
        self.post(f"/api/campaigns/{camp_id}/generate", {})
        status, msgs, _, _ = self.get(f"/api/messages?campaign_id={camp_id}")
        self.assertEqual(status, 200)
        mid = msgs["messages"][0]["id"]
        status, _, _, _ = self.post(f"/api/messages/{mid}/reject", {})
        self.assertEqual(status, 200)

        status, ev, _, _ = self.get("/api/events")
        skipped = [e for e in ev["events"] if e["type"] == "message_skipped"]
        self.assertTrue(skipped)
        self.assertEqual(skipped[0]["actor"], "member@example.com")


class MembersApiTest(ServerTestBase):
    """Per-account isolation: each signed-in account sees and acts on ONLY
    itself. The roster never exposes other registrants, and another account's
    id is not readable/editable/deletable. Plus self-delete and the gate."""

    def test_isolation_and_gate(self):
        status, body, _, _ = self.get("/api/members")
        self.assertEqual(status, 200)
        self.assertEqual(len(body["members"]), 1)
        me = body["members"][0]
        self.assertEqual(me["email"], "member@example.com")

        # A second account comes into existence (self-registration happens
        # out-of-band in production; the add endpoint stands in here). It must
        # NOT re-cookie the caller as the new user.
        status, _, headers, _ = self.post("/api/members", body={
            "email": "second@example.com", "password": "another-pass-123",
            "display_name": "Second"})
        self.assertEqual(status, 200)
        self.assertNotIn("Set-Cookie", headers)

        # Isolation: the roster STILL shows only you — never the other account.
        status, body, _, _ = self.get("/api/members")
        self.assertEqual(len(body["members"]), 1)
        self.assertEqual(body["members"][0]["email"], "member@example.com")

        # The other account's id is opaque to you: read/edit/delete all 404.
        from outreach import auth
        conn = self.httpd.RequestHandlerClass.conn
        second = [u for u in auth.list_users(conn)
                  if u["email"] == "second@example.com"][0]
        for method in ("GET", "PUT", "DELETE"):
            status, _, _, _ = self.request(method, f"/api/members/{second['id']}")
            self.assertEqual(status, 404, method)
        # The second account still exists — you simply can't touch it.
        self.assertTrue(any(u["email"] == "second@example.com"
                            for u in auth.list_users(conn)))

        # Self-delete is still refused (self / last-member guard → 400).
        status, _, _, _ = self.request("DELETE", f"/api/members/{me['id']}")
        self.assertEqual(status, 400)

        # Gate: without a session cookie the endpoint is 401.
        saved, self.cookie = self.cookie, None
        status, _, _, _ = self.get("/api/members")
        self.assertEqual(status, 401)
        self.cookie = saved


class WorkspacesApiTest(ServerTestBase):
    """Supabase-style workspaces: each user owns one; an owner adds others; an
    added user switches into it and shares its data; non-members can't."""

    def _register_second(self):
        # Create a second account without disturbing the owner's session.
        status, _, _, _ = self.post("/api/members", body={
            "email": "second@example.com", "password": "another-pass-123",
            "display_name": "Second"})
        self.assertEqual(status, 200)

    def test_memory_is_private_and_versioned_across_workspaces(self):
        path = "/api/assistant/memory"
        owner = "member@example.com"
        self._register_second()
        self.post("/api/workspace/members", {"email": "second@example.com"})
        data = {"workspace": owner, "notes": ["Private"], "revision": 0}
        self.assertEqual(self.request("PUT", path, data)[0], 200)
        self.assertEqual(self.request("PUT", path, data)[0], 409)
        self.assertEqual(self.request("PUT", path, dict(data, notes=["a"*301]))[0], 400)
        _, _, headers, _ = self.post("/api/auth/login", {
            "email": "second@example.com", "password": "another-pass-123"})
        self.cookie = self._cookie_from(headers)
        self.assertEqual(self.request("PUT", path, data)[0], 409)
        own = dict(data, workspace="second@example.com", notes=["Own"])
        self.assertEqual(self.request("PUT", path, own)[0], 200)
        self.assertEqual(self.post("/api/workspace/switch", {"workspace": owner})[0], 200)
        self.assertEqual(self.get(path)[1]["notes"], [])
        self.assertEqual(self.request("PUT", path, dict(data, notes=["Shared context"]))[0], 200)
        self.post("/api/workspace/switch", {"workspace": own["workspace"]})
        self.assertEqual(self.get(path)[1]["notes"], ["Own"])

    def test_add_switch_share_and_access_control(self):
        owner_email = "member@example.com"
        owner_cookie = self.cookie
        self._register_second()

        # Owner's own contact, created in the owner's workspace.
        status, _, _, _ = self.post("/api/contacts", body={
            "first_name": "Owned", "email": "owned@target.example"})
        self.assertEqual(status, 200)

        # Owner adds the second user to their workspace.
        status, body, _, _ = self.post("/api/workspace/members",
                                       body={"email": "second@example.com"})
        self.assertEqual(status, 200, body)

        # Owner still sees only their own workspace in the switcher.
        status, body, _, _ = self.get("/api/workspaces")
        self.assertEqual({w["owner"] for w in body["workspaces"]}, {owner_email})

        # Sign in as the second user (separate cookie).
        status, _, headers, _ = self.post("/api/auth/login", body={
            "email": "second@example.com", "password": "another-pass-123"})
        self.assertEqual(status, 200)
        self.cookie = self._cookie_from(headers)

        # They see TWO workspaces: their own + the one they were added to.
        status, body, _, _ = self.get("/api/workspaces")
        owners = {w["owner"] for w in body["workspaces"]}
        self.assertEqual(owners, {"second@example.com", owner_email})
        self.assertEqual(body["active"], "second@example.com")  # own by default

        # Their own workspace does NOT contain the owner's contact.
        status, body, _, _ = self.get("/api/contacts")
        self.assertNotIn("owned@target.example", [c["email"] for c in body["contacts"]])

        # Switch into the owner's workspace; now they share its data.
        status, _, _, _ = self.post("/api/workspace/switch",
                                    body={"workspace": owner_email})
        self.assertEqual(status, 200)
        status, body, _, _ = self.get("/api/contacts")
        self.assertIn("owned@target.example", [c["email"] for c in body["contacts"]])

        # A non-owner cannot add members to the active (owner's) workspace.
        status, _, _, _ = self.post("/api/workspace/members",
                                    body={"email": "x@y.co"})
        self.assertEqual(status, 403)

        # Cannot switch into a workspace they don't belong to.
        status, _, _, _ = self.post("/api/workspace/switch",
                                    body={"workspace": "stranger@nowhere.example"})
        self.assertEqual(status, 400)

        # Owner removes them; their next request falls back to their own data.
        self.cookie = owner_cookie
        status, _, _, _ = self.post("/api/workspace/members/remove",
                                    body={"email": "second@example.com"})
        self.assertEqual(status, 200)
        status, _, headers, _ = self.post("/api/auth/login", body={
            "email": "second@example.com", "password": "another-pass-123"})
        self.cookie = self._cookie_from(headers)
        status, body, _, _ = self.get("/api/contacts")
        self.assertNotIn("owned@target.example", [c["email"] for c in body["contacts"]])


class DomainProviderApiTest(ServerTestBase):
    """Connecting a sending domain to an email provider (Resend): the endpoint
    stores the connection, hides the API key, and marks it verified on refresh.
    The provider HTTP layer is stubbed so no network call happens."""

    def _save_domain(self, domain="mail.example.com"):
        status, _, _, _ = self.post("/api/domains",
                                    {"domain": domain, "role": "sending"})
        self.assertEqual(status, 200)
        doms = self.get("/api/domains")[1]["domains"]
        return [d for d in doms if d["domain"] == domain][0]["id"]

    def test_catalog_lists_providers(self):
        status, body, _, _ = self.get("/api/providers")
        self.assertEqual(status, 200)
        ids = [p["id"] for p in body["providers"]]
        self.assertEqual(ids[:2], ["resend", "postmark"])     # API providers first
        for pid in ("sendgrid", "ses", "mailgun", "brevo"):
            self.assertIn(pid, ids)                           # more are offered
        self.assertTrue(body["providers"][0]["steps"])        # guided setup present

    def test_connect_hides_key_then_refresh_verifies(self):
        from outreach import secrets, providers
        if not secrets.available():
            self.skipTest("cryptography not installed")
        did = self._save_domain()
        saved_connect = providers.connect_domain
        providers.connect_domain = lambda provider, creds, domain, region=None: {
            "remote_id": "rid1", "status": "pending", "region": "us-east-1",
            "records": [{"label": "DKIM", "type": "TXT",
                         "name": "resend._domainkey", "value": "p=abc",
                         "ttl": "Auto", "priority": None, "status": "not_started"}]}
        try:
            status, body, _, _ = self.post(
                f"/api/domains/{did}/provider/connect",
                {"provider": "resend", "api_key": "re_secret_abcdef",
                 "from_email": "bryan@mail.example.com", "from_name": "Bryan"})
            self.assertEqual(status, 200, body)
            self.assertEqual(body["status"], "pending")
            self.assertTrue(body["records"])
        finally:
            providers.connect_domain = saved_connect

        dom = [d for d in self.get("/api/domains")[1]["domains"]
               if d["id"] == did][0]
        self.assertEqual(dom["provider"], "resend")
        self.assertEqual(dom["from_email"], "bryan@mail.example.com")
        self.assertIsInstance(dom["provider_records"], list)
        self.assertIsNone(dom["verified_at"])                 # pending, not verified
        # The encrypted key ref and the key itself never reach the client.
        self.assertNotIn("provider_secret_ref", dom)
        self.assertNotIn("re_secret_abcdef", json.dumps(
            self.get("/api/domains")[1]))

        saved_refresh = providers.refresh_domain
        providers.refresh_domain = lambda provider, creds, remote_id: {
            "status": "verified", "records": []}
        try:
            status, body, _, _ = self.post(
                f"/api/domains/{did}/provider/refresh", {})
            self.assertEqual(status, 200, body)
            self.assertEqual(body["status"], "verified")
            self.assertTrue(body["verified_at"])
        finally:
            providers.refresh_domain = saved_refresh
        dom = [d for d in self.get("/api/domains")[1]["domains"]
               if d["id"] == did][0]
        self.assertTrue(dom["verified_at"])
        self.assertEqual(dom["provider_status"], "verified")

    def test_connect_rejects_smtp_provider_and_unknown(self):
        did = self._save_domain("relay.example.com")
        status, body, _, _ = self.post(
            f"/api/domains/{did}/provider/connect",
            {"provider": "sendgrid", "api_key": "x"})
        self.assertEqual(status, 400)          # smtp-kind: guided to My Mailbox
        status, _, _, _ = self.post(
            f"/api/domains/{did}/provider/connect", {"provider": "nope"})
        self.assertEqual(status, 400)

    def test_disconnect_clears_and_requires_fields(self):
        from outreach import secrets, providers
        if not secrets.available():
            self.skipTest("cryptography not installed")
        did = self._save_domain("dc.example.com")
        # Missing key field → 400.
        status, _, _, _ = self.post(
            f"/api/domains/{did}/provider/connect", {"provider": "resend"})
        self.assertEqual(status, 400)
        saved = providers.connect_domain
        providers.connect_domain = lambda *a, **k: {
            "remote_id": "r", "status": "pending", "region": "us-east-1",
            "records": []}
        try:
            self.post(f"/api/domains/{did}/provider/connect",
                      {"provider": "resend", "api_key": "re_k",
                       "from_email": "a@dc.example.com"})
        finally:
            providers.connect_domain = saved
        status, _, _, _ = self.post(
            f"/api/domains/{did}/provider/disconnect", {})
        self.assertEqual(status, 200)
        dom = [d for d in self.get("/api/domains")[1]["domains"]
               if d["id"] == did][0]
        self.assertIsNone(dom["provider"])


class DomainVerifyTest(ServerTestBase):
    """Connecting a sending domain: a live DNS check (stubbed here) flips the
    saved domain to verified, and a later failing check un-verifies it."""

    def test_verify_sets_and_clears(self):
        from outreach import dns_checks
        status, _, _, _ = self.post("/api/domains",
                                    body={"domain": "mail.example.com", "role": "sending"})
        self.assertEqual(status, 200)
        status, body, _, _ = self.get("/api/domains")
        dom = body["domains"][0]
        self.assertIsNone(dom.get("verified_at"))

        saved = dns_checks.verify_domain
        try:
            dns_checks.verify_domain = lambda d, dkim_selector=None, timeout=5.0: {
                "checked": True, "domain": d, "via": "test", "connected": True,
                "spf": {"found": True, "value": "v=spf1 -all"},
                "dmarc": {"found": True, "value": "v=DMARC1; p=none"},
                "mx": {"found": True, "hosts": ["mx.example.com"]}}
            status, body, _, _ = self.post(f"/api/domains/{dom['id']}/verify", body={})
            self.assertEqual(status, 200)
            self.assertTrue(body["connected"])
            self.assertTrue(body["verified_at"])
            status, body, _, _ = self.get("/api/domains")
            self.assertTrue(body["domains"][0]["verified_at"])

            # A later failing check clears the verified stamp (honest status).
            dns_checks.verify_domain = lambda d, dkim_selector=None, timeout=5.0: {
                "checked": True, "domain": d, "via": "test", "connected": False,
                "spf": {"found": False}, "dmarc": {"found": False},
                "mx": {"found": False}}
            status, body, _, _ = self.post(f"/api/domains/{dom['id']}/verify", body={})
            self.assertFalse(body["connected"])
            self.assertIsNone(body["verified_at"])
            status, body, _, _ = self.get("/api/domains")
            self.assertIsNone(body["domains"][0]["verified_at"])
        finally:
            dns_checks.verify_domain = saved


class PublicModeTest(ServerTestBase):
    """Hosted mode (OUTREACH_PUBLIC): the loopback-only Host restriction is
    relaxed and the CSRF guard becomes a strict same-origin check. Default
    (loopback) behavior is covered by the hardening tests above; here we flip
    config.PUBLIC on the live handler and verify the hosted-mode branches."""
    AUTO_AUTH = False

    def setUp(self):
        super().setUp()
        self._prev_public = config.PUBLIC
        config.PUBLIC = True

    def tearDown(self):
        config.PUBLIC = self._prev_public
        super().tearDown()

    def test_arbitrary_host_accepted(self):
        # Loopback-only mode would 400 this; hosted mode trusts the proxy Host.
        status, raw, _, _ = self.get("/", host="demo.vercel.app", want_raw=True)
        self.assertEqual(status, 200)
        self.assertIn(b"Outreach", raw)

    def test_same_origin_post_allowed_and_cookie_is_secure(self):
        status, body, headers, _ = self.post(
            "/api/auth/register",
            body={"email": "a@b.co", "password": "abcdefghij", "display_name": "A"},
            host="demo.vercel.app", headers={"Origin": "https://demo.vercel.app"})
        self.assertEqual(status, 200, body)
        self.assertIn("Secure", headers.get("Set-Cookie", ""))

    def test_cross_origin_post_refused(self):
        status, body, _, _ = self.post(
            "/api/auth/register", body={"email": "x@y.co", "password": "abcdefghij"},
            host="demo.vercel.app", headers={"Origin": "https://evil.example"})
        self.assertEqual(status, 403, body)

    def test_no_origin_cli_post_allowed(self):
        # A CLI/no-Origin request is still permitted (Host validation applies).
        status, body, _, _ = self.request(
            "POST", "/api/auth/register",
            body={"email": "cli@y.co", "password": "abcdefghij"},
            host="demo.vercel.app")
        self.assertEqual(status, 200, body)


class UnsubscribeEndpointTest(ServerTestBase):
    """The public one-click unsubscribe landing: a valid signed token opts the
    address out (adds an opt_out suppression); a bad token is refused; no login
    is required."""

    def test_valid_token_suppresses(self):
        from outreach import unsubscribe
        # Members see opt-outs that concern their own contacts.
        self.post("/api/contacts", {"first_name": "Bob", "email": "bob@target.example"})
        tok = unsubscribe.make_token("bob@target.example")
        status, raw, _, ctype = self.get(f"/api/unsubscribe?u={tok}", want_raw=True)
        self.assertEqual(status, 200)
        self.assertIn("text/html", ctype)
        self.assertIn(b"unsubscribed", raw.lower())
        status, sups, _, _ = self.get("/api/suppressions")
        self.assertEqual(status, 200)
        rows = [s for s in sups["suppressions"] if s.get("email") == "bob@target.example"]
        self.assertTrue(rows and rows[0]["reason"] == "opt_out")

    def test_invalid_token_rejected(self):
        status, raw, _, _ = self.get("/api/unsubscribe?u=garbage", want_raw=True)
        self.assertEqual(status, 400)

    def test_public_no_auth_required(self):
        from outreach import unsubscribe
        tok = unsubscribe.make_token("nocookie@target.example")
        self.cookie = None  # drop the session — endpoint must still work
        status, raw, _, _ = self.get(f"/api/unsubscribe?u={tok}", want_raw=True)
        self.assertEqual(status, 200)


class MemberPrivacyTest(ServerTestBase):
    """Meetings and the do-not-email list belong to the member who made them."""

    def test_meetings_and_suppressions_are_private(self):
        _, ct, _, _ = self.post("/api/contacts", {"first_name": "Al", "email": "al@a.example"})
        self.post("/api/meetings", {"title": "Private", "contact_id": ct["id"],
                                    "scheduled_at": "2030-01-01T10:00"})
        _, sup, _, _ = self.post("/api/suppressions", {"email": "blocked@a.example"})
        self.post("/api/domains", {"domain": "a-sender.example"})
        mine = self.cookie
        status, _, hdrs, _ = self.post("/api/auth/register", {
            "email": "other@b.example", "password": "another-pass-123"})
        self.assertEqual(status, 200)
        self.cookie = hdrs["Set-Cookie"].split(";")[0]
        self.assertEqual(self.get("/api/meetings")[1]["meetings"], [])
        self.assertEqual(self.get("/api/suppressions")[1]["suppressions"], [])
        self.assertEqual(self.get("/api/dashboard")[1]["metrics"]["meetings_upcoming"], 0)
        self.assertNotIn("a-sender", str(self.get("/api/readiness")[1]))
        self.assertEqual(self.request("DELETE", f"/api/suppressions/{sup['id']}")[0], 404)
        self.assertEqual(self.post("/api/meetings", {
            "title": "x", "contact_id": ct["id"], "company_id": 1,
            "scheduled_at": "2030-01-01T10:00"})[0], 404)
        self.cookie = mine
        self.assertEqual(len(self.get("/api/meetings")[1]["meetings"]), 1)
        self.assertEqual(self.request("DELETE", f"/api/suppressions/{sup['id']}")[0], 200)

    def test_duplicate_account_and_unsaved_opt_out_are_reported(self):
        from unittest import mock
        from outreach import models, unsubscribe
        body = {"email": "twice@b.example", "password": "another-pass-123"}
        self.assertEqual(self.post("/api/auth/register", body)[0], 200)
        status, r, _, _ = self.post("/api/auth/register", body)
        self.assertEqual((status, "already exists" in r["error"]), (400, True))
        tok = unsubscribe.make_token("bob@target.example")
        with mock.patch.object(models, "add_suppression", side_effect=RuntimeError("down")):
            self.assertEqual(self.get(f"/api/unsubscribe?u={tok}", want_raw=True)[0], 503)


class WorkerEndpointTest(ServerTestBase):
    """POST /api/worker/run is disabled unless OUTREACH_WORKER_TOKEN is set, and
    then requires the matching token (header or ?token=)."""

    def test_disabled_without_token(self):
        status, body, _, _ = self.post("/api/worker/run", {})
        self.assertEqual(status, 404)

    def test_enabled_with_token(self):
        from outreach import config as cfg
        old = cfg.WORKER_TOKEN
        cfg.WORKER_TOKEN = "s3cret-token"
        try:
            status, body, _, _ = self.post("/api/worker/run", {},
                                           headers={"X-Worker-Token": "s3cret-token"})
            self.assertEqual(status, 200, body)
            self.assertIn("sent", body)
            self.assertIn("campaigns", body)
            bad, _, _, _ = self.post("/api/worker/run", {},
                                     headers={"X-Worker-Token": "wrong"})
            self.assertEqual(bad, 403)
            # Cron callers use GET with an Authorization: Bearer token.
            gstatus, gbody, _, _ = self.get(
                "/api/worker/run",
                headers={"Authorization": "Bearer s3cret-token"})
            self.assertEqual(gstatus, 200, gbody)
            self.assertIn("inbox", gbody)
            gbad, _, _, _ = self.get(
                "/api/worker/run",
                headers={"Authorization": "Bearer nope"})
            self.assertEqual(gbad, 403)
        finally:
            cfg.WORKER_TOKEN = old


class CompanyEnrichEndpointTest(ServerTestBase):
    """POST /enrich suggests (saves nothing); /enrich/save is insert-only and
    reports duplicates. Website fetch is mocked — no network."""

    TEAM_HTML = (
        '<html><body>'
        '<a href="mailto:sam@enrichco.example">Sam Rivera</a>'
        '<a href="mailto:info@enrichco.example">Enquiries</a>'
        '</body></html>')

    def _company(self):
        status, c, _, _ = self.post("/api/companies",
                                    {"name": "EnrichCo", "domain": "enrichco.example"})
        self.assertEqual(status, 200, c)
        return c["id"]

    def test_company_edit_reports_a_duplicate_and_keeps_other_fields(self):
        a = self.post("/api/companies", {"name": "Twin", "domain": "twin.example"})[1]["id"]
        b = self.post("/api/companies", {"name": "Solo", "industry": "dentist"})[1]["id"]
        put = lambda body: self.request("PUT", f"/api/companies/{b}", body)[:2]
        self.assertEqual(put({"domain": "solo.example", "website": "https://solo.example"})[0], 200)
        got = self.get(f"/api/companies/{b}")[1]
        self.assertEqual((got["domain"], got["industry"]), ("solo.example", "dentist"))
        status, body = put({"name": "Twin", "domain": "twin.example"})
        self.assertEqual(status, 409, body)
        self.assertIn("already have", body["error"])
        self.assertEqual(self.get(f"/api/companies/{a}")[1]["name"], "Twin")

    def test_followups_are_approved_with_the_email_they_were_shown_with(self):
        ct = self.post("/api/contacts", {"first_name": "Fay", "email": "fay@fu.example"})[1]["id"]
        camp = self.post("/api/campaigns", {"name": "Followed"})[1]["id"]
        self.request("PUT", f"/api/campaigns/{camp}", {"steps": [
            {"subject": "1", "body": "b"}, {"subject": "2", "body": "b", "wait_days": 3}]})
        self.post(f"/api/campaigns/{camp}/review", {"contact_ids": [ct]})
        url = f"/api/campaigns/{camp}/followups"
        got = self.get(url)[1]
        self.assertFalse(got["replies_seen"])
        item = {k: got["items"][0][k] for k in ("contact_id", "step", "recipient", "key")}
        for bad in ({}, {"items": []}, {"items": [{**item, "contact_id": True}]},
                    {"items": [{**item, "key": None}]}, {"items": ["x"]}):
            self.assertEqual(self.post(url + "/approve", bad)[0], 400, bad)
        self.assertEqual(self.post(url + "/approve", {"items": [item]})[1],
                         {"approved": 1, "changed": 0})
        self.assertTrue(self.get(url)[1]["items"][0]["approved"])
        self.assertEqual(self.request("DELETE", url)[1], {"withdrawn": 1})
        self.assertEqual(self.get("/api/campaigns/999999/followups")[0], 404)
        self.assertEqual(self.post("/api/campaigns/999999/followups/approve",
                                   {"items": [item]})[0], 404)

    def test_remove_from_campaign_keeps_the_contact(self):
        ct = self.post("/api/contacts", {"first_name": "Rem", "email": "rem@rm.example"})[1]["id"]
        camp = self.post("/api/campaigns", {"name": "Removing"})[1]["id"]
        self.request("PUT", f"/api/campaigns/{camp}", {"steps": [{"subject": "1", "body": "b"}]})
        self.post(f"/api/campaigns/{camp}/review", {"contact_ids": [ct]})
        url = f"/api/campaigns/{camp}/people/{ct}"
        self.assertEqual(self.post(url + "/add-back", {})[0], 404)
        self.assertEqual(self.request("DELETE", url)[:2], (200, {"stopped": 1}))
        self.assertEqual(self.get(f"/api/contacts/{ct}")[0], 200)
        self.assertEqual([p["contact_id"] for p in self.get(f"/api/campaigns/{camp}")[1]["removed"]], [ct])
        self.assertEqual(self.get(f"/api/messages?campaign_id={camp}")[1]["messages"], [])
        self.assertEqual(self.post(url + "/add-back", {})[:2], (200, {"restored": 1}))
        self.assertEqual(self.get(f"/api/campaigns/{camp}")[1]["removed"], [])
        self.assertEqual(self.request("DELETE", f"/api/campaigns/{camp}/people/999999")[0], 404)

    def test_history_routes(self):
        co = self.post("/api/companies", {"name": "Traced"})[1]["id"]
        ct = self.post("/api/contacts", {"first_name": "Tess", "company_id": co})[1]["id"]
        self.request("PUT", f"/api/contacts/{ct}", {"title": "CEO"})
        camp = self.post("/api/campaigns", {"name": "Traced"})[1]["id"]
        for path, first, last in ((f"contacts/{ct}", "Edited", "Added"),
                                  (f"companies/{co}", "Contact added", "Added"),
                                  (f"campaigns/{camp}", "Created", "Created")):
            status, body = self.get(f"/api/{path}/history")[:2]
            self.assertEqual(status, 200, body)
            texts = [e["text"] for e in body["entries"]]
            self.assertEqual((texts[0], texts[-1]), (first, last))
            self.assertTrue(body["created_at"].endswith("+00:00"))
        self.assertEqual(self.get("/api/contacts/999999/history")[0], 404)

    def test_company_pin_is_kept_until_the_address_changes(self):
        from unittest.mock import patch
        cid = self.post("/api/companies", {"name": "Pinned", "location": "Makati",
                                           "lat": 14.55, "lon": 121.02})[1]["id"]
        url = f"/api/companies/{cid}"
        put = lambda **body: self.request("PUT", url, body)[0]
        pin = lambda: (lambda c: (c["lat"], c["lon"]))(self.get(url)[1])
        self.assertEqual(put(industry="dentist"), 200)
        self.assertEqual(pin(), (14.55, 121.02))
        for lat, lon in ((91, 0), (0, 181), (1, None), ("1", "2"), (True, 1)):
            self.assertEqual(put(lat=lat, lon=lon), 400)
        self.assertEqual(put(location="Cebu"), 200)
        self.assertEqual(pin(), (None, None))
        self.assertEqual(self.get("/api/places?q=ab")[1], {"places": []})
        self.assertEqual(self.get("/api/places/reverse?lat=nan&lon=2")[0], 400)
        with patch("outreach.prospect.find_places", return_value={"places": []}) as find:
            self.assertEqual(self.get("/api/places?full=1&q=Main%20St")[0], 200)
            find.assert_called_once_with("Main St", full=True)

    def test_contact_joins_its_company_and_leaves_with_it(self):
        cid = self.post("/api/companies", {"name": "Joinery"})[1]["id"]
        new = {"first_name": "Al", "email": "al@joinery.example"}
        self.assertEqual(self.post("/api/contacts", dict(new, company_id=99999))[0], 404)
        ct = self.post("/api/contacts", dict(new, company_id=cid))[1]["id"]
        row = next(c for c in self.get("/api/companies")[1]["companies"] if c["id"] == cid)
        self.assertEqual(row["contact_count"], 1)
        self.request("DELETE", f"/api/companies/{cid}")
        self.assertNotIn(ct, [c["id"] for c in self.get("/api/contacts")[1]["contacts"]])

    def _mock_fetch(self):
        from outreach import enrich
        pages = {"https://enrichco.example/team": self.TEAM_HTML}

        def fake(url, **kw):
            if url in pages:
                return url, pages[url]
            return url, "<html></html>"
        return enrich, fake

    def test_enrich_then_save_insert_only(self):
        cid = self._company()
        enrich, fake = self._mock_fetch()
        saved = enrich.safe_fetch
        enrich.safe_fetch = fake
        try:
            st, r, _, _ = self.post(f"/api/companies/{cid}/enrich", {})
            self.assertEqual(st, 200, r)
            sam = [s for s in r["suggestions"] if s["first_name"] == "Sam"]
            self.assertTrue(sam)
            self.assertEqual(r["company_inbox"], "info@enrichco.example")
            # /enrich saved nothing on its own.
            st2, lst, _, _ = self.get(f"/api/companies/{cid}")
            self.assertFalse(any(ct["first_name"] == "Sam" for ct in lst["contacts"]))
            # Save the suggestion explicitly.
            st3, saveres, _, _ = self.post(
                f"/api/companies/{cid}/enrich/save", {"people": sam})
            self.assertEqual(st3, 200, saveres)
            self.assertEqual(len(saveres["created"]), 1)
            # Saving again is a no-op (duplicate), not an overwrite.
            st4, again, _, _ = self.post(
                f"/api/companies/{cid}/enrich/save", {"people": sam})
            self.assertEqual(len(again["created"]), 0)
            self.assertEqual(len(again["skipped"]), 1)
        finally:
            enrich.safe_fetch = saved

    def test_save_requires_people(self):
        cid = self._company()
        st, body, _, _ = self.post(f"/api/companies/{cid}/enrich/save", {"people": []})
        self.assertEqual(st, 400)


class DeliveryWebhookEndpointTest(ServerTestBase):
    """POST /api/webhooks/delivery is disabled until a provider + secret are
    set; once enabled it requires a valid signature and routes hard bounces
    into the suppression list."""

    def test_disabled_by_default(self):
        status, body, _, _ = self.post("/api/webhooks/delivery",
                                       {"email": "x@y.example", "type": "bounce"})
        self.assertEqual(status, 404)

    def test_valid_signature_suppresses_bad_signature_rejected(self):
        import hashlib
        import hmac as _hmac
        import json as _json
        from outreach import config as cfg
        oldp, olds = cfg.WEBHOOK_PROVIDER, cfg.WEBHOOK_SECRET
        cfg.WEBHOOK_PROVIDER, cfg.WEBHOOK_SECRET = "hmac_sha256", "whsek"
        try:
            raw = _json.dumps({"email": "bouncer@acme.example",
                               "type": "hard_bounce"}).encode()
            sig = _hmac.new(b"whsek", raw, hashlib.sha256).hexdigest()
            status, body, _, _ = self.post("/api/webhooks/delivery", raw,
                                           headers={"X-Signature": sig})
            self.assertEqual(status, 200, body)
            self.assertEqual(body["suppressed"], 1)
            # A tampered/invalid signature is refused (fail-closed).
            bad, _, _, _ = self.post("/api/webhooks/delivery", raw,
                                     headers={"X-Signature": "deadbeef"})
            self.assertEqual(bad, 403)
            # The recipient is now on the suppression list, for members it concerns.
            self.post("/api/contacts", {"first_name": "Bo", "email": "bouncer@acme.example"})
            status, sups, _, _ = self.get("/api/suppressions")
            emails = [s["email"] for s in sups["suppressions"]]
            self.assertIn("bouncer@acme.example", emails)
        finally:
            cfg.WEBHOOK_PROVIDER, cfg.WEBHOOK_SECRET = oldp, olds


class ReadinessEndpointTest(ServerTestBase):
    """GET /api/readiness reports the three capabilities (SMTP unchecked /
    needs_setup here, never probed); the authorized POST probe never attempts
    a connection when SMTP is unconfigured. Both require a session."""

    def test_report_requires_auth(self):
        self.cookie = None
        status, _, _, _ = self.get("/api/readiness")
        self.assertEqual(status, 401)

    def test_report_shape(self):
        status, body, _, _ = self.get("/api/readiness")
        self.assertEqual(status, 200, body)
        for k in ("smtp", "domain_auth", "webhook"):
            self.assertIn(k, body["checks"])
            self.assertIn(body["checks"][k]["status"],
                          ("ready", "needs_setup", "unchecked"))
        # The test environment configures no SMTP mailbox.
        self.assertEqual(body["checks"]["smtp"]["status"], "needs_setup")
        self.assertFalse(body["live_sending"])

    def test_authorized_smtp_check_unconfigured_needs_setup(self):
        # No mailbox configured -> the probe is not attempted (no network).
        status, body, _, _ = self.post("/api/readiness/smtp-check", {})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["checks"]["smtp"]["status"], "needs_setup")


class AIDraftEndpointTest(ServerTestBase):
    """POST /api/messages/{id}/draft suggests via AI. Disabled by default
    (400); when enabled (mocked client) it returns a suggestion and saves
    nothing."""

    def _a_message_id(self):
        self.post("/api/reseed", {})
        self.post("/api/campaigns/1/generate", {})
        _, d, _, _ = self.get("/api/messages?status=pending_approval&campaign_id=1")
        return d["messages"][0]["id"]

    def test_no_key_returns_400(self):
        # No per-member key saved → drafting refuses (400).
        mid = self._a_message_id()
        status, _, _, _ = self.post(f"/api/messages/{mid}/draft", {})
        self.assertEqual(status, 400)

    def test_enabled_returns_suggestion_without_saving(self):
        from outreach import drafter, secrets
        if not secrets.available():
            self.skipTest("cryptography not installed")
        mid = self._a_message_id()
        before = self.get(f"/api/messages/{mid}")[1]
        # Member saves their own key (encrypted); stub the live client so no
        # network call happens.
        status, _, _, _ = self.request(
            "PUT", "/api/ai/key", {"api_key": "sk-ant-not-real-123456"})
        self.assertEqual(status, 200)
        saved = drafter._make_client
        drafter._make_client = lambda api_key, model, provider="anthropic": (
            lambda system, prompt: '{"subject":"Hi there","body":"A short body."}')
        try:
            status, body, _, _ = self.post(f"/api/messages/{mid}/draft", {})
            self.assertEqual(status, 200, body)
            self.assertEqual(body["suggestion"]["subject"], "Hi there")
            after = self.get(f"/api/messages/{mid}")[1]
            self.assertEqual(after["subject"], before["subject"])     # NOT saved
            self.assertEqual(after["revision"], before["revision"])
            self.assertEqual(after["status"], "pending_approval")
        finally:
            drafter._make_client = saved

    def test_saved_profiles_switch_and_meter_chat(self):
        from unittest.mock import patch
        from outreach import secrets
        if not secrets.available():
            self.skipTest("cryptography not installed")
        key_path = "/api/ai/key"
        chat_path = "/api/assistant/threads"
        def ask(text):
            status, chat, _, _ = self.post(chat_path, {"workspace": "member@example.com", "text": text})
            self.assertEqual(status, 200, chat)
            return chat["messages"][-1]["content"]
        a = {"api_key": "sk-first-test-1111", "provider": "anthropic", "model": "a"}
        b = {"api_key": "sk-second-test-2222", "provider": "openai", "model": "b", "add": True}
        self.assertEqual(self.request("PUT", key_path, a)[0], 200)
        self.assertEqual(self.post("/api/ai/models", {"provider": "openai"})[0], 400)
        self.assertEqual(self.request("PUT", key_path, {"provider": "openai"})[0], 400)
        status, state, _, _ = self.request("PUT", key_path, b)
        self.assertEqual(status, 200, state)
        self.assertEqual(len(state["profiles"]), 2)
        self.assertNotIn("sk-first", json.dumps(state))
        self.assertNotIn("sk-second", json.dumps(state))
        self.assertNotIn("secret_ref", json.dumps(state))
        self.assertIn("openai", ask("list models"))
        with patch("outreach.drafter.urllib.request.urlopen") as send:
            response = send.return_value.__enter__.return_value
            response.read.return_value = json.dumps({
                "choices": [{"message": {"content": '{"reply":"hello"}'}}],
                "usage": {"total_tokens": 42}}).encode()
            self.assertEqual(ask("hello"), "hello")
            self.assertEqual(send.call_args.args[0].get_header("Authorization"), "Bearer " + b["api_key"])
            self.assertIn("anthropic", ask("switch to a"))
            response.read.return_value = json.dumps({
                "content": [{"type": "text", "text": '{"reply":"hi"}'}],
                "usage": {"input_tokens": 20, "output_tokens": 3}}).encode()
            self.assertEqual(ask("hello"), "hi")
            self.assertEqual(send.call_args.args[0].get_header("X-api-key"), a["api_key"])
            self.assertIn("23 reported tokens", ask("show usage"))
            self.assertEqual(send.call_count, 2)
        state = self.get(key_path)[1]
        self.assertEqual({u["model"]: u["tokens"] for u in state["usage"]}, {"a": 23, "b": 42})
        self.assertEqual(self.request("PUT", key_path, {"profile_id": 9999})[0], 400)
        self.assertEqual(self.request("DELETE", key_path)[1]["model"], "b")
        self.assertFalse(self.request("DELETE", key_path)[1]["configured"])

    def test_key_status_never_returns_plaintext(self):
        from outreach import secrets
        if not secrets.available():
            self.skipTest("cryptography not installed")
        self.request("PUT", "/api/ai/key",
                     {"api_key": "sk-ant-not-real-998877", "model": "m"})
        status, body, _, _ = self.get("/api/ai/key")
        self.assertEqual(status, 200)
        self.assertTrue(body["configured"])
        self.assertEqual(body["hint"], "8877")
        self.assertNotIn("998877", json.dumps(body))
        # Remove it again.
        status, body, _, _ = self.request("DELETE", "/api/ai/key")
        self.assertEqual(status, 200)
        self.assertFalse(self.get("/api/ai/key")[1]["configured"])

    def test_enrich_key_routes_store_and_clear(self):
        from outreach import secrets
        if not secrets.available():
            self.skipTest("cryptography not installed")
        status, body, _, _ = self.get("/api/enrich/key")
        self.assertEqual(status, 200)
        self.assertFalse(body["configured"])
        self.assertIn("hunter", body["providers"])
        status, body, _, _ = self.request(
            "PUT", "/api/enrich/key",
            {"api_key": "hunter-not-real-445566", "provider": "hunter"})
        self.assertEqual(status, 200, body)
        self.assertTrue(body["configured"])
        self.assertEqual(body["hint"], "5566")
        self.assertNotIn("445566", json.dumps(body))  # plaintext never leaks
        status, _, _, _ = self.request("DELETE", "/api/enrich/key")
        self.assertEqual(status, 200)
        self.assertFalse(self.get("/api/enrich/key")[1]["configured"])


class MailboxEndpointTest(ServerTestBase):
    """My Mailbox endpoints. Transport is mocked (the server runs in-process,
    so patching outreach.mailer/inbox affects it). Passwords never echoed."""

    def _connect(self, **over):
        body = {"from_email": "m@acme.test", "from_name": "M",
                "smtp_host": "smtp.test", "smtp_user": "m@acme.test",
                "smtp_password": "pw-123",
                "imap_host": "imap.test", "imap_user": "m@acme.test",
                "imap_password": "pw-123"}
        body.update(over)
        return self.post("/api/mailboxes", body)

    def test_create_and_list_never_echo_secrets(self):
        status, body, _, _ = self._connect()
        self.assertEqual(status, 200, body)
        mb = body["mailbox"]
        self.assertNotIn("secret_ref", mb)
        self.assertNotIn("pw-123", json.dumps(body))   # password never returned
        status, body, _, _ = self.get("/api/mailboxes")
        self.assertEqual(len(body["mailboxes"]), 1)
        self.assertEqual(body["mailboxes"][0]["from_email"], "m@acme.test")

    def test_verify_smtp_endpoint_sets_timestamp(self):
        from outreach import mailer
        _, body, _, _ = self._connect()
        mid = body["mailbox"]["id"]
        orig = mailer.verify_connection
        mailer.verify_connection = lambda st=None: None
        try:
            status, body, _, _ = self.post(f"/api/mailboxes/{mid}/verify-smtp", {})
        finally:
            mailer.verify_connection = orig
        self.assertEqual(status, 200, body)
        self.assertIsNotNone(body["mailbox"]["smtp_verified_at"])

    def test_send_test_needs_matching_confirm_from(self):
        from outreach import mailer
        _, body, _, _ = self._connect()
        mid = body["mailbox"]["id"]
        orig = mailer.verify_connection
        mailer.verify_connection = lambda st=None: None
        try:
            self.post(f"/api/mailboxes/{mid}/verify-smtp", {})
        finally:
            mailer.verify_connection = orig
        # Wrong confirmation of the sender -> refused.
        status, _, _, _ = self.post(f"/api/mailboxes/{mid}/send-test",
                                    {"to": "x@dest.test", "confirm_from": "wrong@x.test"})
        self.assertEqual(status, 400)
        # Correct confirmation + mocked transport -> sent from the mailbox From.
        sent = {}
        orig_s = mailer.send

        def fake_send(to, subject, body, from_email=None, from_name=None,
                      message_id=None, settings=None):
            sent.update(to=to, from_email=from_email)

        mailer.send = fake_send
        try:
            status, body, _, _ = self.post(f"/api/mailboxes/{mid}/send-test",
                                           {"to": "x@dest.test",
                                            "confirm_from": "m@acme.test"})
        finally:
            mailer.send = orig_s
        self.assertEqual(status, 200, body)
        self.assertEqual(sent["from_email"], "m@acme.test")
        self.assertEqual(sent["to"], "x@dest.test")

    def test_poll_requires_imap_verified(self):
        _, body, _, _ = self._connect()
        mid = body["mailbox"]["id"]
        # IMAP not verified yet -> refused (400), not a crash.
        status, _, _, _ = self.post(f"/api/mailboxes/{mid}/poll", {})
        self.assertEqual(status, 400)

    def test_delete_endpoint(self):
        _, body, _, _ = self._connect()
        mid = body["mailbox"]["id"]
        status, _, _, _ = self.request("DELETE", f"/api/mailboxes/{mid}")
        self.assertEqual(status, 200)
        _, body, _, _ = self.get("/api/mailboxes")
        self.assertEqual(len(body["mailboxes"]), 0)


class AssistantApiTest(ServerTestBase):
    """Nova chat endpoint: gated on an AI key, validates input, and executes the
    assistant's own write actions server-side. The model is never called here."""

    def test_nova_domain_setup_and_verification(self):
        from unittest.mock import patch
        path = "/api/assistant/threads"
        data = {"workspace": "member@example.com"}
        with patch("outreach.drafter.is_enabled", return_value=True), patch(
                "outreach.drafter.complete_json", return_value={"actions": [
                    {"type": "add_domain", "domain": "example.com"}]}):
            status, chat, _, _ = self.post(path, dict(data, text="Add my domain example.com"))
        self.assertEqual(status, 200, chat)
        self.assertIn("not verified", chat["messages"][-1]["content"])
        with patch("outreach.drafter.is_enabled", return_value=True), patch(
                "outreach.drafter.complete_json", return_value={"actions": [
                    {"type": "verify_domain", "domain": "example.com"}]}), patch(
                "outreach.dns_checks.verify_domain", return_value={"connected": False}):
            status, chat, _, _ = self.post(path, dict(data, text="Check my domain"))
        self.assertEqual(status, 200, chat)
        self.assertIn("DNS is not verified", chat["messages"][-1]["content"])
        self.assertEqual(self.get("/api/senders")[1]["senders"], [])

    def test_nova_memory_chat_controls_and_recall(self):
        from unittest.mock import patch
        path = "/api/assistant/threads"
        data = {"workspace": "member@example.com"}
        note = "Use a conversational tone"
        status, chat, _, _ = self.post(path, dict(data, text="Remember that " + note))
        self.assertEqual(status, 200, chat)
        self.assertNotIn(note, json.dumps(chat))
        self.post(path, dict(data, text="Remember that " + note))
        with patch("outreach.drafter.is_enabled", return_value=True), \
                patch("outreach.drafter.complete_json", return_value={"reply": "OK"}) as model:
            def ask():
                status, chat, _, _ = self.post(path, dict(data, text="Hello"))
                self.assertEqual(status, 200, chat)
                return model.call_args.args[2]
            self.assertIn(note, ask())
            chat = self.post(path, dict(data, text="Show my memories"))[1]
            url = f"{path}/{chat['id']}"
            self.assertIn("1. " + note, chat["messages"][-1]["content"])
            self.assertNotIn(note, json.dumps(self.get(url)[1]))
            self.assertEqual(self.post(url, dict(data, length=2, text="Edit memory 1 to Keep it short"))[0], 200)
            prompt = ask()
            self.assertIn("Keep it short", prompt)
            self.assertNotIn(note, prompt)
            self.post(url, dict(data, length=4, text="Show my memories"))
            self.post(url, dict(data, length=6, text="Forget memory 1"))
            self.assertNotIn("saved_notes", ask())

    def test_nova_configure_it_recovers_from_link_only(self):
        from unittest.mock import patch
        path = "/api/assistant/threads"
        cid = self.post("/api/campaigns", {"name": "Warm Leads Outreach"})[1]["id"]
        self.post("/api/contacts", {"email": "al@x.io", "first_name": "Al"})
        data = {"workspace": "member@example.com"}
        nav = {"reply": "I've opened Campaigns", "actions": [{"type": "navigate", "href": "#/campaigns"}]}
        actions = [{"type": "configure_campaign", "daily_limit": 12, "timezone": "Asia/Manila",
                    "quiet_start": "19:00", "quiet_end": "08:00"},
                   {"type": "create_first_step", "subject": "Hi {{first_name}}", "body": "Coffee?"},
                   {"type": "add_followup", "step_number": 2, "wait_days": 3,
                    "subject": "Checking back", "body": "Any thoughts?"},
                   {"type": "generate_drafts"}]
        plan = {"actions": [dict(a, campaign_id=cid) for a in actions]}
        with patch("outreach.drafter.is_enabled", return_value=True), \
                patch("outreach.drafter.complete_json", side_effect=[
                    {"reply": "Should I configure step 1?"}, nav, plan, nav,
                    {"actions": [{"type": "approve_and_send", "campaign_id": cid}]}]) as model:
            chat = self.post(path, dict(data, text="Draft for Warm Leads Outreach, 12/day with a follow-up"))[1]
            url = f"{path}/{chat['id']}"
            status, chat, _, _ = self.post(url, dict(data, text="configure it", length=2))
            self.assertEqual(status, 200, chat)
            self.assertIn("Draft for Warm Leads Outreach", model.call_args.args[2])
            msg = chat["messages"][-1]
            self.assertEqual(msg["actions"], [])
            self.assertIn("Drafted 1 email", msg["content"])
            self.assertNotIn("opened", msg["content"])
            blocked = self.post(url, dict(data, text="configure it", length=4))[1]
            self.assertIn("haven't changed", blocked["messages"][-1]["content"])
        with patch("outreach.drafter.is_enabled", return_value=True), \
                patch("outreach.drafter.complete_json", return_value={
                    "actions": [{"type": "show_drafts", "campaign_id": cid}]}):
            review = self.post(url, dict(data, text="show drafts", length=6))[1]
            msg = review["messages"][-1]
            self.assertNotIn("Coffee?", json.dumps(msg))    # a link, never the copy
            self.assertEqual((msg["results"][0]["title"], msg["results"][0]["href"]),
                             ("1 draft ready", "#/review"))
        campaign = self.get(f"/api/campaigns/{cid}")[1]
        self.assertEqual((campaign["daily_limit"], campaign["timezone"]), (12, "Asia/Manila"))
        self.assertEqual([s["wait_days"] for s in campaign["steps"]], [0, 3])
        msgs = self.get(f"/api/messages?campaign_id={cid}")[1]["messages"]
        self.assertEqual([m["status"] for m in msgs], ["pending_approval"])

    def test_nova_auto_creates_missing_step_before_drafting(self):
        from unittest.mock import patch
        cid = self.post("/api/campaigns", {"name": "Warm Leads"})[1]["id"]
        status, contact, _, _ = self.post("/api/contacts", {"email": "al@x.io", "first_name": "Al"})
        self.assertEqual(status, 200, contact)
        with patch("outreach.drafter.is_enabled", return_value=True), \
                patch("outreach.drafter.complete_json", side_effect=[
                    {"actions": [{"type": "generate_drafts", "campaign_id": cid}]},
                    {"subject": "Hello", "body": "Quick question"}]):
            status, chat, _, _ = self.post("/api/assistant/threads",
                {"workspace": "member@example.com", "text": "Generate drafts"})
        self.assertEqual(status, 200, chat)
        self.assertIn("Drafted 1 email", chat["messages"][-1]["content"])

    def test_nova_missing_step_overrides_false_success(self):
        # No sequence step AND no contacts: Nova must not claim it made drafts.
        # It now creates a starter step 1 (so the user isn't dead-ended) but
        # still reports the truth — no drafts, no eligible recipients — and
        # strips the model's false intent/steps. No draft messages are created.
        from unittest.mock import patch
        cid = self.post("/api/campaigns", {"name": "Warm Leads Outreach"})[1]["id"]
        path = "/api/assistant/threads"
        result = {"reply": "I've generated drafts!", "intent": "I'll generate drafts.",
                  "steps": ["Drafts ready"], "actions": [{"type": "generate_drafts",
                                                          "campaign_id": cid}]}
        with patch("outreach.drafter.is_enabled", return_value=True), \
                patch("outreach.drafter.complete_json", return_value=result):
            status, chat, _, _ = self.post(path, {"workspace": "member@example.com",
                                                  "text": "Generate drafts"})
        self.assertEqual(status, 200, chat)
        msg = chat["messages"][-1]
        self.assertIn("no eligible recipients", msg["content"])
        self.assertNotIn("Drafted", msg["content"])
        self.assertFalse(msg["intent"])
        self.assertFalse(msg["steps"])
        self.assertEqual(self.get(f"{path}/{chat['id']}")[1], chat)
        self.assertEqual(self.get(f"/api/messages?campaign_id={cid}")[1]["messages"], [])

    def test_nova_vague_set_sender_resolves_ready_domain(self):
        # "set my sending domain" with no address named: Nova resolves the
        # member's ready sender itself, even when the model emits no action.
        import sqlite3 as _sq
        from unittest.mock import patch
        cid = self.post("/api/campaigns", {"name": "Warm"})[1]["id"]
        db = _sq.connect(self.db_path)
        try:
            db.execute(
                "INSERT INTO sending_domains (owner_email, domain, role, "
                "verified_at, from_email, from_name) VALUES (?,?,?,?,?,?)",
                ("member@example.com", "aiyige.online", "sending",
                 "2026-01-01", "hi@aiyige.online", "Aii"))
            db.commit()
        finally:
            db.close()
        path = "/api/assistant/threads"
        result = {"reply": "Sure!", "intent": "Setting it.", "steps": [],
                  "actions": []}   # model fumbles — no concrete sender action
        with patch("outreach.drafter.is_enabled", return_value=True), \
                patch("outreach.drafter.complete_json", return_value=result):
            status, chat, _, _ = self.post(path, {"workspace": "member@example.com",
                                                  "text": "set my sending domain"})
        self.assertEqual(status, 200, chat)
        camp = self.get(f"/api/campaigns/{cid}")[1]
        self.assertEqual(camp["from_email"], "hi@aiyige.online")

    def test_nova_completes_partial_setup_from_thread(self):
        from unittest.mock import patch
        cid = self.post("/api/campaigns", {"name": "Warm Leads"})[1]["id"]
        other = self.post("/api/campaigns", {"name": "Cold Leads"})[1]["id"]
        self.post("/api/contacts", {"email": "al@x.io", "first_name": "Al"})
        path = "/api/assistant/threads"
        data = {"workspace": "member@example.com"}
        sender = {"email": "hi@example.com", "name": "Team", "via": "domain"}
        with patch("outreach.drafter.is_enabled", return_value=True), \
                patch("outreach.assistant._sending_identities", return_value=([sender], [])), \
                patch("outreach.drafter.complete_json", side_effect=[
                    {"reply": "Warm Leads has no sender."},
                    {"actions": [{"type": "navigate", "href": "#/campaigns"}]}]):
            chat = self.post(path, dict(data, text="What is missing on Warm Leads?"))[1]
            status, chat, _, _ = self.post(f"{path}/{chat['id']}", dict(
                data, length=2, text="create draft for that and set my sending domains"))
        self.assertEqual(status, 200, chat)
        self.assertIn("hi@example.com", chat["messages"][-1]["content"])
        self.assertEqual(self.get(f"/api/campaigns/{cid}")[1]["from_email"], sender["email"])
        self.assertFalse(self.get(f"/api/campaigns/{other}")[1]["from_email"])
        msgs = self.get(f"/api/messages?campaign_id={cid}")[1]["messages"]
        self.assertEqual([m["status"] for m in msgs], ["pending_approval"])

    def _nova(self, text, *actions, reply="ok", **extra):
        from unittest.mock import patch
        with patch("outreach.drafter.is_enabled", return_value=True), \
                patch("outreach.drafter.complete_json",
                      return_value={"reply": reply, "actions": list(actions)}) as model:
            status, chat, _, _ = self.post("/api/assistant/threads", dict(
                {"workspace": "member@example.com", "text": text}, **extra))
        self.assertEqual(status, 200, chat)
        self.nova_prompt = model.call_args.args[2]
        return chat["messages"][-1]["content"]

    def _audience(self):
        """Three contacts, an old two-person list, and a provider-connected
        domain whose name is what recipients see."""
        import sqlite3 as _sq
        ids = [self.post("/api/contacts", {"first_name": n, "email": n + "@x.io"})[1]["id"]
               for n in ("qew", "sam", "lee")]
        warm = self.post("/api/lists", {"name": "warm leads", "contact_ids": ids[1:]})[1]["id"]
        self.post(f"/api/lists/{warm}/contacts", {"contact_ids": ids[1:]})
        cid = self.post("/api/campaigns", {"name": "ai b2b saas"})[1]["id"]
        db = _sq.connect(self.db_path)
        db.execute("INSERT INTO sending_domains (owner_email,domain,role,verified_at,provider,"
                   "provider_status,from_email,from_name) VALUES (?,?,?,?,?,?,?,?)",
                   ("member@example.com", "aiyige.online", "sending", "2026-01-01", "resend",
                    "verified", "customer@aiyige.online", "Maple Syrup"))
        db.commit()
        db.close()
        return ids, warm, cid

    def _drafts(self, cid):
        return self.get(f"/api/messages?campaign_id={cid}")[1]["messages"]

    BUILD = ("for the campaign create another list called ai b2b saas as well add all contacts "
             "in there use that and add to the campaign and then actrivate")

    def test_nova_new_list_is_the_audience_and_activates(self):
        ids, warm, cid = self._audience()
        for wrong in ({"list_id": warm}, {}, {"list_id": 99999}):
            with self.subTest(wrong=wrong):
                camp = self.post("/api/campaigns", {"name": f"Camp{len(str(wrong))}"})[1]["id"]
                out = self._nova(
                    self.BUILD,
                    {"type": "set_campaign_status", "campaign_id": camp, "status": "active"},
                    {"type": "create_list", "name": f"new {camp}"},
                    {"type": "add_to_list", "list_name": f"new {camp}", "all": True},
                    {"type": "create_first_step", "campaign_id": camp,
                     "subject": "Quick question", "body": "Hi {{first_name}}\n\nBest,\n{{sender_name}}"},
                    dict({"type": "generate_drafts", "campaign_id": camp}, **wrong),
                    client_timezone="Asia/Manila")
                self.assertIn(f"Drafted 3 emails", out)
                self.assertIn(f"using the list “new {camp}”", out)
                self.assertIn("3 drafts still need your approval", out)
                msgs = self._drafts(camp)
                self.assertEqual({m["contact_id"] for m in msgs}, set(ids))
                self.assertEqual({m["status"] for m in msgs}, {"pending_approval"})
                self.assertTrue(all(m["body"].endswith("Best,\nMaple Syrup") for m in msgs))
                c = self.get(f"/api/campaigns/{camp}")[1]
                self.assertEqual((c["status"], c["timezone"]), ("active", "Asia/Manila"))

    def test_nova_correction_adds_missing_person_and_repairs_signature(self):
        import sqlite3 as _sq
        ids, warm, cid = self._audience()
        full = self.post("/api/lists", {"name": "ai b2b saas"})[1]["id"]
        self.post(f"/api/lists/{full}/contacts", {"contact_ids": ids})
        self._nova("draft", {"type": "create_first_step", "campaign_id": cid, "subject": "Hey",
                             "body": "Hi {{first_name}}\n\nBest,\n{{sender_name}}"},
                   {"type": "generate_drafts", "campaign_id": cid, "list_id": warm})
        db = _sq.connect(self.db_path)      # the state production is in now
        db.execute("UPDATE messages SET body=replace(body,'Maple Syrup','')")
        db.commit()
        db.close()
        # The model repeats its mistake; the list the user names wins.
        out = self._nova("no use the ai b2b saas contact list",
                         {"type": "generate_drafts", "campaign_id": cid, "list_id": warm})
        self.assertIn("Drafted 1 email", out)
        self.assertIn("2 already had", out)
        self.assertIn("Refreshed 2", out)
        msgs = self._drafts(cid)
        self.assertEqual({m["contact_id"] for m in msgs}, set(ids))
        self.assertTrue(all(m["body"].endswith("Best,\nMaple Syrup") for m in msgs))

    def test_nova_reports_skips_and_never_widens_a_missing_list(self):
        ids, warm, cid = self._audience()
        self.post("/api/suppressions", {"email": "qew@x.io"})
        out = self._nova("draft it", {"type": "generate_drafts", "campaign_id": cid,
                                      "list_name": "ghost"})
        self.assertIn("couldn't find the list", out)
        self.assertEqual(self._drafts(cid), [])
        out = self._nova("create drafts for everyone", {"type": "create_first_step",
                         "campaign_id": cid, "subject": "a", "body": "b"},
                         {"type": "generate_drafts", "campaign_id": cid})
        self.assertIn("from all contacts", out)
        self.assertIn("Skipped 1 on your do-not-email list: qew@x.io", out)

    def test_nova_activation_only_on_request_and_questions_survive(self):
        ids, warm, cid = self._audience()
        on = {"type": "set_campaign_status", "campaign_id": cid, "status": "active"}
        new = {"type": "create_list", "name": "A"}
        status = lambda: self.get(f"/api/campaigns/{cid}")[1]["status"]
        for text in ("create a list A", "create a list A, don't activate",
                     "create a list A so I can activate later"):
            self._nova(text, new, on)
            self.assertEqual(status(), "draft", text)
        self.assertIn("haven't activated", self._nova("create a list A then activate", new))
        out = self._nova("make a list A", new, reply="Done. Delete the old one too?")
        self.assertIn("Delete the old one too?", out)
        self.assertNotIn("Done.", out)

    def test_nova_edits_steps_drafts_and_contacts(self):
        ids, warm, cid = self._audience()
        self._nova("draft for everyone", {"type": "create_first_step", "campaign_id": cid, "subject": "Old",
                             "body": "Hi {{first_name}}"},
                   {"type": "generate_drafts", "campaign_id": cid})
        out = self._nova("change sam's email", {"type": "edit_draft", "campaign_id": cid,
                         "contact_id": ids[1], "body": "Just for Sam"})
        self.assertIn("needs your approval", out)
        self.assertIn('"open_campaign_detail"', self.nova_prompt)
        self.assertIn("Hi lee", self.nova_prompt)
        lee = next(m for m in self._drafts(cid) if m["contact_id"] == ids[2])
        self.assertEqual(self.post(f"/api/messages/{lee['id']}/approve", {
            "expected_revision": lee["revision"], "expected_recipient": "lee@x.io"})[0], 200)
        out = self._nova("reword step 1", {"type": "edit_step", "campaign_id": cid,
                         "step_number": 1, "subject": "New"})
        self.assertIn("1 pending draft now", out)
        got = {m["contact_id"]: (m["subject"], m["body"], m["status"]) for m in self._drafts(cid)}
        self.assertEqual(got[ids[0]], ("New", "Hi qew", "pending_approval"))
        self.assertEqual(got[ids[1]], ("Old", "Just for Sam", "pending_approval"))
        self.assertEqual(got[ids[2]], ("Old", "Hi lee", "approved"))
        self._nova("edit qew", {"type": "edit_contact", "contact_id": ids[0],
                                "last_name": "Ed", "company_name": "Acme"})
        c = self.get(f"/api/contacts/{ids[0]}")[1]
        self.assertEqual((c["first_name"], c["last_name"], c["email"]), ("qew", "Ed", "qew@x.io"))
        self.assertTrue(c["company_id"])
        self.assertIn("already uses", self._nova("edit qew", {
            "type": "edit_contact", "contact_id": ids[0], "email": "SAM@x.io"}))
        self.assertIn("couldn't", self._nova("edit", {"type": "edit_step", "campaign_id": 999,
                                                       "subject": "x"}))

    def test_nova_sender_change_keeps_name_and_uses_device_zone(self):
        self._audience()
        self._nova("create campaign Z", {"type": "create_campaign", "name": "Z"},
                   client_timezone="Asia/Manila")
        z = next(c for c in self.get("/api/campaigns")[1]["campaigns"] if c["name"] == "Z")
        self.assertEqual(z["timezone"], "Asia/Manila")
        self.request("PUT", f"/api/campaigns/{z['id']}", {"from_name": "Bryan"})
        self._nova("set the sender", {"type": "set_campaign_from", "campaign_id": z["id"],
                                      "from_email": "hi@aiyige.online"}, open_campaign_id=z["id"])
        self.assertEqual(self.get(f"/api/campaigns/{z['id']}")[1]["from_name"], "Bryan")
        self._nova("create campaign Y", {"type": "create_campaign", "name": "Y"},
                   client_timezone="Not/AZone")
        self.assertIn("Y", [c["name"] for c in self.get("/api/campaigns")[1]["campaigns"]])

    def test_review_bulk_reject_restore_delete(self):
        ids, warm, cid = self._audience()
        self._nova("draft for everyone", {"type": "create_first_step", "campaign_id": cid, "subject": "Hi",
                             "body": "Hello {{first_name}}"},
                   {"type": "generate_drafts", "campaign_id": cid})
        bulk = lambda action, mids: self.post("/api/messages/bulk",
                                              {"action": action, "ids": mids})
        by = lambda: {m["contact_id"]: m for m in self._drafts(cid)}
        a, b, c = (by()[i]["id"] for i in ids)
        self.assertEqual(bulk("explode", [a])[0], 400)
        self.assertEqual(bulk("reject", [])[0], 400)
        self.assertEqual(bulk("reject", ["1"])[0], 400)
        status, r, _, _ = bulk("reject", [a, b, a, 999999])
        self.assertEqual((status, r["done"]), (200, [a, b]))
        self.assertEqual(r["failed"], [{"id": 999999, "reason": "message not found"}])
        self.assertEqual({m["status"] for m in by().values()}, {"skipped", "pending_approval"})
        # Rejected people are not drafted again; restoring needs fresh approval.
        self.assertIn("already has drafts", self._nova(
            "create drafts for everyone", {"type": "generate_drafts", "campaign_id": cid}))
        self.assertEqual(bulk("restore", [a, c])[1]["done"], [a])
        self.assertEqual((by()[ids[0]]["status"], by()[ids[0]]["revision"]),
                         ("pending_approval", 2))
        self.assertEqual(self.post(f"/api/messages/{b}/restore", {})[0], 200)
        # Delete removes unsent drafts only, and that person can be drafted again.
        self.assertEqual(self.request("DELETE", f"/api/messages/{b}")[0], 200)
        self.assertEqual(self.request("DELETE", f"/api/messages/{b}")[0], 404)
        self.assertEqual(bulk("delete", [a])[1]["done"], [a])
        self.assertEqual(set(by()), {ids[2]})
        self.assertIn("Drafted 2 emails", self._nova(
            "create drafts for everyone", {"type": "generate_drafts", "campaign_id": cid}))
        self.post(f"/api/messages/{c}/approve", {"expected_revision": 1,
                                                 "expected_recipient": "lee@x.io"})
        self.request("PUT", f"/api/campaigns/{cid}", {"quiet_start": "00:00",
                                                      "quiet_end": "00:00"})
        self.assertEqual(self.post(f"/api/campaigns/{cid}/simulate-send", {})[1]["sent"], 1)
        status, r, _, _ = bulk("delete", [c])
        self.assertEqual(r["done"], [])
        self.assertIn("history", r["failed"][0]["reason"])
        self.assertEqual(by()[ids[2]]["status"], "sent")
        # Another account can't touch these drafts.
        mine, other = self.cookie, by()[ids[0]]["id"]
        _, _, headers, _ = self.post("/api/auth/register", {
            "email": "other@example.com", "password": "test-password-123"})
        self.cookie = self._cookie_from(headers)
        self.assertEqual(bulk("delete", [other])[1]["done"], [])
        self.assertEqual(self.request("DELETE", f"/api/messages/{other}")[0], 404)
        self.cookie = mine
        self.assertEqual(by()[ids[0]]["status"], "pending_approval")

    def test_nova_first_step_and_drafts_through_chat(self):
        from unittest.mock import patch
        cid = self.post("/api/campaigns", {"name": "Warm Leads Outreach"})[1]["id"]
        contact = self.post("/api/contacts", {"first_name": "Dana", "email": "dana@acme.com"})[1]
        self.post("/api/contacts", {"first_name": "Bo", "email": "bo@acme.com"})
        lid = self.post("/api/lists", {"name": "Warm"})[1]["id"]
        self.post(f"/api/lists/{lid}/contacts", {"contact_ids": [contact["id"]]})
        first = {"type": "create_first_step", "campaign_id": cid,
                 "subject": "Hello {{first_name}}", "body": "Can we talk?"}
        draft = {"type": "generate_drafts", "campaign_id": cid, "list_id": lid}
        data = {"workspace": "member@example.com", "open_campaign_id": cid,
                "text": "create step 1"}
        path = "/api/assistant/threads"
        with patch("outreach.drafter.is_enabled", return_value=True), \
                patch("outreach.drafter._key_and_model", return_value=("test", "test", "test")), \
                patch("outreach.drafter._make_client") as provider:
            client = provider.return_value
            client.return_value = json.dumps({"reply": "Drafted 99", "actions": [first, draft]})
            status, chat, _, _ = self.post(path, data)
            self.assertEqual(status, 200, chat)
            system, prompt = client.call_args.args
            self.assertIn("create_first_step", system)
            self.assertIn(f'"open_campaign_id": {cid}', prompt)
            self.assertIn('"step_count": 0', prompt)
            msg = chat["messages"][-1]
            self.assertIn("Created step 1", msg["content"])
            self.assertIn("Drafted 1 email", msg["content"])
            self.assertNotIn("99", msg["content"])
            self.assertTrue(msg["campaign_changed"])
            client.return_value = json.dumps({"actions": [dict(first, subject="Replacement"), draft]})
            again = self.post(path, data)[1]["messages"][-1]
            self.assertIn("already exists", again["content"])
            client.return_value = json.dumps({"actions": [dict(draft, list_id=99999)]})
            self.assertIn("couldn't", self.post(path, data)[1]["messages"][-1]["content"])
        steps = self.get(f"/api/campaigns/{cid}")[1]["steps"]
        self.assertEqual([s["subject"] for s in steps], [first["subject"]])
        msgs = self.get(f"/api/messages?campaign_id={cid}")[1]["messages"]
        self.assertEqual([(m["subject"], m["status"]) for m in msgs],
                         [("Hello Dana", "pending_approval")])

    def test_nova_writes_first_sequence_when_model_only_links(self):
        # The user asks Nova to create the first sequence for a specific list, but
        # the model just hands back a link (no step action). Nova must write step 1
        # itself and still draft for the chosen list — not bounce to Campaigns.
        from unittest.mock import patch
        path = "/api/assistant/threads"
        cid = self.post("/api/campaigns", {"name": "Warm Leads Outreach"})[1]["id"]
        contact = self.post("/api/contacts", {"first_name": "Dana", "email": "dana@acme.com"})[1]
        self.post("/api/contacts", {"first_name": "Bo", "email": "bo@acme.com"})
        lid = self.post("/api/lists", {"name": "Warm"})[1]["id"]
        self.post(f"/api/lists/{lid}/contacts", {"contact_ids": [contact["id"]]})
        data = {"workspace": "member@example.com", "open_campaign_id": cid,
                "text": "create the first sequence and draft for the Warm list"}
        link = {"reply": "I've opened Campaigns so you can add a step.",
                "actions": [{"type": "navigate", "href": "#/campaigns"},
                            {"type": "generate_drafts", "campaign_id": cid, "list_id": lid}]}
        copy = {"subject": "Hi {{first_name}}", "body": "Can we talk?"}
        with patch("outreach.drafter.is_enabled", return_value=True), \
                patch("outreach.drafter.complete_json", side_effect=[link, copy]):
            status, chat, _, _ = self.post(path, data)
            self.assertEqual(status, 200, chat)
            msg = chat["messages"][-1]
            self.assertIn("Created step 1", msg["content"])
            self.assertIn("Drafted 1 email", msg["content"])  # only the Warm list member
            self.assertNotIn("opened", msg["content"])
            self.assertEqual(msg["actions"], [])
        steps = self.get(f"/api/campaigns/{cid}")[1]["steps"]
        self.assertEqual([s["subject"] for s in steps], ["Hi {{first_name}}"])
        msgs = self.get(f"/api/messages?campaign_id={cid}")[1]["messages"]
        self.assertEqual([(m["subject"], m["status"]) for m in msgs],
                         [("Hi Dana", "pending_approval")])

    def test_private_chat_history_and_autonomous_actions(self):
        from unittest.mock import patch
        path = "/api/assistant/threads"
        data = {"workspace": "member@example.com", "text": "First question"}
        with patch("outreach.drafter.is_enabled", return_value=True), \
                patch("outreach.assistant.respond", return_value={
                    "reply": "On it.", "steps": ["Checked"], "actions": [
                        {"type": "create_list", "name": "VIPs"},
                        {"type": "navigate", "href": "#/review", "label": "Review"}]
                }) as respond:
            status, chat, _, _ = self.post(path, data)
            self.assertEqual(status, 200, chat)
            url = f"{path}/{chat['id']}"
            self.assertEqual(self.get(url)[1], chat)
            self.assertEqual(self.get(path)[1]["threads"][0]["title"], data["text"])
            # Nova carried out the write action itself — the list now exists, the
            # reply reports it, and only the navigation action reaches the UI.
            msg = chat["messages"][1]
            self.assertEqual([a["type"] for a in msg["actions"]], ["navigate"])
            self.assertIn("VIPs", msg["content"])
            self.assertIn("VIPs", [l["name"] for l in self.get("/api/lists")[1]["lists"]])
            # Optimistic-concurrency + workspace guards still hold.
            self.assertEqual(self.post(url, dict(data, length=0))[0], 409)
            self.assertEqual(self.post(url, dict(data, length=2, workspace="other"))[0], 409)
            self.assertEqual(self.post(url, dict(data, length=2, text="Next"))[0], 200)
            relayed = [m["content"] for m in respond.call_args.args[1]]
            self.assertEqual(relayed[0], "First question")
            self.assertEqual(relayed[-1], "Next")
        self.assertEqual(self.request("PUT", url, {"title": "Renamed"})[0], 200)
        self.assertEqual(self.get(url)[1]["title"], "Renamed")
        original = self.cookie
        _, _, headers, _ = self.post("/api/auth/register", {
            "email": "other@example.com", "password": "test-password-123"})
        self.cookie = self._cookie_from(headers)
        self.assertEqual(self.get(path)[1]["threads"], [])
        self.assertEqual(self.get(url)[0], 404)
        self.assertEqual(self.request("DELETE", url)[0], 404)
        self.cookie = original
        self.assertEqual(self.request("DELETE", url)[0], 200)
        self.assertEqual(self.get(path)[1]["threads"], [])

    def test_create_list_then_add_contacts_same_turn(self):
        # Regression: Nova made the list but "added" no contacts because the
        # add_to_list referenced the brand-new list's id (absent from the
        # snapshot) and was dropped. Now it resolves the list by name and the
        # contact actually lands — and the note reports the verified count.
        from unittest.mock import patch
        self.post("/api/contacts", {"first_name": "Dana", "email": "dana@acme.com"})
        path = "/api/assistant/threads"
        actions = [{"type": "create_list", "name": "Leads"},
                   {"type": "add_to_list", "list_name": "Leads", "all": True}]
        with patch("outreach.drafter.is_enabled", return_value=True), \
                patch("outreach.assistant.respond", return_value={
                    "reply": "On it.", "actions": actions, "dropped": 0}):
            status, chat, _, _ = self.post(
                path, {"workspace": "member@example.com",
                       "text": "make a Leads folder and add everyone"})
            self.assertEqual(status, 200, chat)
        content = chat["messages"][1]["content"]
        self.assertIn("Created the list", content)
        self.assertIn("Added 1 contact", content)
        self.assertIn("now has 1", content)
        # And the membership really persisted.
        lid = next(l["id"] for l in self.get("/api/lists")[1]["lists"]
                   if l["name"] == "Leads")
        members = self.get(f"/api/contacts?list_id={lid}")[1]["contacts"]
        self.assertEqual([c["email"] for c in members], ["dana@acme.com"])

    def test_create_campaign_then_configure_same_turn(self):
        # Regression: "activate it / set the From" did nothing when the campaign
        # was created in the same turn (its id wasn't in the snapshot). Now these
        # resolve the campaign by name and actually apply.
        from unittest.mock import patch
        path = "/api/assistant/threads"
        actions = [
            {"type": "create_campaign", "name": "Warm Leads Outreach"},
            {"type": "set_campaign_from", "campaign_name": "Warm Leads Outreach",
             "from_email": "hi@acme.com", "from_name": "Me"},
            {"type": "set_campaign_status", "campaign_name": "Warm Leads Outreach",
             "status": "active"},
        ]
        with patch("outreach.drafter.is_enabled", return_value=True), \
                patch("outreach.assistant.respond", return_value={
                    "reply": "Done.", "actions": actions, "dropped": 0}):
            status, chat, _, _ = self.post(
                path, {"workspace": "member@example.com",
                       "text": "make Warm Leads Outreach, use my domain, activate"})
            self.assertEqual(status, 200, chat)
        content = chat["messages"][1]["content"]
        self.assertIn("Set the sender", content)
        self.assertIn("Activated", content)
        camp = next(c for c in self.get("/api/campaigns")[1]["campaigns"]
                    if c["name"] == "Warm Leads Outreach")
        self.assertEqual(camp["status"], "active")
        self.assertEqual(camp["from_email"], "hi@acme.com")

    def test_long_chat_is_compacted_into_summary(self):
        from unittest.mock import patch
        from outreach import assistant
        path = "/api/assistant/threads"
        with patch("outreach.drafter.is_enabled", return_value=True), \
                patch("outreach.assistant.respond", return_value={
                    "reply": "ok", "actions": []}) as respond, \
                patch("outreach.assistant.COMPACT_MAX_MESSAGES", 6), \
                patch("outreach.assistant.COMPACT_KEEP", 4), \
                patch("outreach.drafter.complete_json",
                      return_value={"summary": "They asked four things."}):
            status, chat, _, _ = self.post(
                path, {"workspace": "member@example.com", "text": "q0"})
            url = f"{path}/{chat['id']}"
            for i in range(1, 4):
                status, chat, _, _ = self.post(url, {
                    "workspace": "member@example.com", "text": f"q{i}",
                    "length": len(chat["messages"])})
                self.assertEqual(status, 200, chat)
            # 8 messages > limit of 6 → summary + the 4 most recent.
            msgs = chat["messages"]
            self.assertEqual(msgs[0]["kind"], assistant.SUMMARY_KIND)
            self.assertEqual(msgs[0]["content"], "They asked four things.")
            self.assertEqual([m["content"] for m in msgs[1:]], ["q2", "ok", "q3", "ok"])
            self.assertEqual(self.get(url)[1]["messages"], msgs)
            # The chat carries on from the compacted state, summary included.
            status, chat, _, _ = self.post(url, {
                "workspace": "member@example.com", "text": "q4", "length": len(msgs)})
            self.assertEqual(status, 200, chat)
            relayed = respond.call_args.args[1]
            self.assertEqual(relayed[0].get("kind"), assistant.SUMMARY_KIND)
            self.assertEqual(relayed[-1]["content"], "q4")

    def test_dropped_action_is_surfaced(self):
        from unittest.mock import patch
        path = "/api/assistant/threads"
        with patch("outreach.drafter.is_enabled", return_value=True), \
                patch("outreach.assistant.respond", return_value={
                    "reply": "All set!", "actions": [], "dropped": 1}):
            _, chat, _, _ = self.post(
                path, {"workspace": "member@example.com", "text": "do a thing"})
        self.assertNotIn("All set!", chat["messages"][1]["content"])
        self.assertIn("couldn't do one part", chat["messages"][1]["content"])

    def test_requires_ai_key(self):
        status, body, _, _ = self.post(
            "/api/assistant/chat", {"messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(status, 400)
        self.assertIn("AI key", body["error"])

    def test_rejects_empty_messages(self):
        status, _, _, _ = self.post("/api/assistant/chat", {"messages": []})
        self.assertEqual(status, 400)

    def test_relays_reply_and_actions_when_enabled(self):
        from outreach import drafter, assistant
        orig_enabled, orig_respond = drafter.is_enabled, assistant.respond
        drafter.is_enabled = lambda conn=None: True
        assistant.respond = lambda conn, msgs, **kw: {
            "persona": "Nova", "reply": "Hello!",
            "actions": [{"type": "navigate", "href": "#/review", "label": "Review"}]}
        try:
            status, body, _, _ = self.post(
                "/api/assistant/chat",
                {"messages": [{"role": "user", "content": "hi"}]})
        finally:
            drafter.is_enabled, assistant.respond = orig_enabled, orig_respond
        self.assertEqual(status, 200, body)
        self.assertEqual(body["reply"], "Hello!")
        self.assertEqual(body["actions"][0]["type"], "navigate")


class AiModelsApiTest(ServerTestBase):
    """POST /api/ai/models: lists real provider models with an entered/saved
    key. The provider call is mocked; no key leaks back."""

    def test_requires_a_key(self):
        status, body, _, _ = self.post("/api/ai/models", {"provider": "openai"})
        self.assertEqual(status, 400)

    def test_lists_models_with_supplied_key(self):
        from outreach import drafter
        orig = drafter.list_models
        drafter.list_models = lambda provider, key: ["gpt-4o", "gpt-4o-mini"]
        try:
            status, body, _, _ = self.post(
                "/api/ai/models",
                {"provider": "openai", "api_key": "sk-entered-123456"})
        finally:
            drafter.list_models = orig
        self.assertEqual(status, 200, body)
        self.assertEqual(body["models"], ["gpt-4o", "gpt-4o-mini"])
        self.assertNotIn("sk-entered-123456", json.dumps(body))


if __name__ == "__main__":
    unittest.main()


class CampaignPeopleApiTest(ServerTestBase):
    """Adding people straight to one campaign: the five routes, CSV mapping,
    preview, audience rules, isolation and limits."""

    def _campaign(self, name="Camp", steps=None):
        status, body, _, _ = self.post("/api/campaigns", {
            "name": name,
            "steps": steps or [{"subject": "Hi {{first_name}}", "body": "Hello {{first_name}}"}]})
        self.assertEqual(status, 200, body)
        return body["id"]

    def _contact(self, first, email, **extra):
        status, body, _, _ = self.post("/api/contacts",
                                       dict({"first_name": first, "email": email}, **extra))
        self.assertEqual(status, 200, body)
        return body["id"]

    def test_add_text_custom_preview_csv_import_and_no_sending(self):
        cid = self._campaign()
        status, r, _, _ = self.post(f"/api/campaigns/{cid}/people", {
            "text": 'Ana Cruz <Ana@X.example>\n"Cruz, Bo" <bo@x.example>\nno email'})
        self.assertEqual(status, 200, r)
        self.assertEqual((r["rows"], r["added"], r["new_contacts"],
                          r["skipped"]["missing"]), (3, 2, 2, 1))
        status, ov, _, _ = self.get(f"/api/campaigns/{cid}/people")
        self.assertEqual(status, 200, ov)
        self.assertTrue(ov["own_people"])
        self.assertEqual(ov["total"], 2)
        ana = next(p for p in ov["people"]
                   if p["email"] == "ana@x.example")
        self.assertEqual((ana["first_name"], ana["last_name"]), ("Ana", "Cruz"))
        self.assertFalse(ana["drafted"])
        self.assertEqual([v["name"] for v in ov["variables"][:12]],
                         ["first_name", "last_name", "full_name", "title",
                          "company", "industry", "location", "email", "phone",
                          "linkedin", "website", "sender_name"])
        # Contact custom variables: dict in API, merge, remove, validation.
        status, _, _, _ = self.request("PUT", f"/api/contacts/{ana['contact_id']}", {
            "custom": {"pain_point": "late\ninvoices", "temp": "x"}})
        self.assertEqual(status, 200)
        status, ct, _, _ = self.get(f"/api/contacts/{ana['contact_id']}")
        self.assertEqual(ct["custom"], {"pain_point": "late\ninvoices", "temp": "x"})
        status, _, _, _ = self.request("PUT", f"/api/contacts/{ana['contact_id']}", {
            "custom": {"temp": "", "pain_point": "new pain"}})
        self.assertEqual(status, 200)
        self.assertEqual(self.get(f"/api/contacts/{ana['contact_id']}")[1]["custom"],
                         {"pain_point": "new pain"})
        for bad in ({"First": "x"}, {"first_name": "x"}, {"x": 5},
                    {"x": "y" * 2001}, "not a dict"):
            status, body, _, _ = self.request(
                "PUT", f"/api/contacts/{ana['contact_id']}", {"custom": bad})
            self.assertEqual(status, 400, (bad, body))
        # GET campaign returns own_people bool; GET people has custom variable.
        status, camp, _, _ = self.get(f"/api/campaigns/{cid}")
        self.assertIs(camp["own_people"], True)
        ov2 = self.get(f"/api/campaigns/{cid}/people")[1]
        v = next(x for x in ov2["variables"] if x["name"] == "pain_point")
        self.assertEqual((v["builtin"], v["filled"]), (False, 1))
        # POST preview renders unsaved text for one person.
        status, p, _, _ = self.post(f"/api/campaigns/{cid}/preview", {
            "subject": "About {{pain_point}} for {{first_name|there}}",
            "body": "Hi {{first_name}}, {{mystery}}", "contact_id": ana["contact_id"]})
        self.assertEqual(status, 200, p)
        self.assertEqual(p["subject"], "About new pain for Ana")
        self.assertIn("Hi Ana", p["body"])
        self.assertEqual(p["unknown"], ["mystery"])
        self.assertEqual((p["contact_name"], p["email"]), ("Ana Cruz", "ana@x.example"))
        # CSV preview + dry run + real import with a custom variable.
        csv_text = ("\ufeffsep=;\r\n"
                    "E-mail;First Name;Company;Website;Pain Point\r\n"
                    "z@x.example;Zed;ZedCo;https://www.zedco.com/x;slow\r\n")
        status, pv, _, _ = self.post(f"/api/campaigns/{cid}/people/preview",
                                     {"csv": csv_text})
        self.assertEqual(status, 200, pv)
        self.assertTrue(pv["has_header"])
        self.assertEqual(pv["rows"], 1)
        targets = [(c["header"], c["target"], c["name"]) for c in pv["columns"]]
        self.assertEqual(targets, [
            ("E-mail", "email", ""), ("First Name", "first_name", ""),
            ("Company", "company_name", ""), ("Website", "company_website", ""),
            ("Pain Point", "custom", "pain_point")])
        self.assertEqual([t["value"] for t in pv["targets"]], [
            "email", "first_name", "last_name", "full_name", "title",
            "company_name", "company_website", "company_industry", "phone",
            "linkedin", "location", "custom", "skip"])
        mapping = [{"index": c["index"], "target": c["target"], "name": c["name"]}
                   for c in pv["columns"]]
        dry = self.post(f"/api/campaigns/{cid}/people/import", {
            "csv": csv_text, "has_header": True, "mapping": mapping,
            "dry_run": True})[1]
        self.assertEqual((dry["dry_run"], dry["added"], dry["new_contacts"]), (True, 1, 1))
        self.assertNotIn("z@x.example",
                         str(self.get("/api/contacts")[1]["contacts"]))
        real = self.post(f"/api/campaigns/{cid}/people/import", {
            "csv": csv_text, "has_header": True, "mapping": mapping})[1]
        self.assertEqual({k: v for k, v in dry.items() if k != "dry_run"},
                         {k: v for k, v in real.items() if k != "dry_run"})
        self.assertEqual(real["variables"], ["pain_point"])
        z = next(c for c in self.get("/api/contacts")[1]["contacts"]
                 if c["email"] == "z@x.example")
        self.assertNotIn("custom", z)
        z_full = self.get(f"/api/contacts/{z['id']}")[1]
        self.assertEqual(z_full["custom"], {"pain_point": "slow"})
        self.assertEqual((z["company_name"], z["company_domain"]), ("ZedCo", "zedco.com"))
        # Re-importing adds nobody and changes nothing.
        again = self.post(f"/api/campaigns/{cid}/people/import", {
            "csv": csv_text, "has_header": True, "mapping": mapping})[1]
        self.assertEqual((again["added"], again["updated_contacts"],
                          again["already_in_campaign"]), (0, 0, 1))
        # Nothing was drafted, approved or sent by any of the adding routes.
        self.assertEqual(self.get(f"/api/messages?campaign_id={cid}")[1]["messages"], [])
        events = self.get("/api/events")[1]["events"]
        self.assertFalse(any(e["type"] in ("message_approved", "message_sent",
                                           "messages_generated") for e in events))

    def test_contact_ids_audience_all_lists_and_campaign_review(self):
        a = self._contact("A", "a@x.example")
        b = self._contact("B", "b@x.example")
        c = self._contact("C", "c@x.example")
        cid = self._campaign()
        r = self.post(f"/api/campaigns/{cid}/people",
                      {"contact_ids": [a, 999999]})[1]
        self.assertEqual((r["added"], r["skipped"]["not_found"]), (1, 1))
        gen = self.post(f"/api/campaigns/{cid}/generate", {})[1]
        self.assertEqual(gen["created"], 1)
        self.assertEqual({m["email"] for m in self.get(
            f"/api/messages?campaign_id={cid}")[1]["messages"]}, {"a@x.example"})
        # audience=all explicitly widens to all contacts.
        allr = self.post(f"/api/campaigns/{cid}/generate",
                         {"audience": "all"})[1]
        self.assertEqual(allr["created"], 2)
        self.assertEqual({m["email"] for m in self.get(
            f"/api/messages?campaign_id={cid}")[1]["messages"]},
            {"a@x.example", "b@x.example", "c@x.example"})
        # Lists and contact_ids still work as before.
        lid = self.post("/api/lists", {"name": "AB", "contact_ids": [a, b]})[1]["id"]
        cid2 = self._campaign("Two")
        rev = self.post(f"/api/campaigns/{cid2}/review", {"list_id": lid})[1]
        self.assertEqual(rev["drafted"], 2)
        self.assertEqual({i["recipient"] for i in rev["items"]},
                         {"a@x.example", "b@x.example"})
        # campaign_review accepts audience=all too.
        cid3 = self._campaign("Three")
        self.post(f"/api/campaigns/{cid3}/people", {"contact_ids": [a]})
        rev_all = self.post(f"/api/campaigns/{cid3}/review", {"audience": "all"})[1]
        self.assertEqual(rev_all["drafted"], 3)
        self.assertEqual({i["recipient"] for i in rev_all["items"]},
                         {"a@x.example", "b@x.example", "c@x.example"})

    def test_two_members_isolated_in_all_five_routes(self):
        cid = self._campaign()
        first_contact = self._contact("First", "first@x.example")
        first_cookie = self.cookie
        _, _, headers, _ = self.post("/api/auth/register", {
            "email": "other@example.com", "password": "test-password-123"})
        self.cookie = self._cookie_from(headers)
        # Five new routes all answer 404 for another member's campaign.
        self.assertEqual(self.get(f"/api/campaigns/{cid}/people")[0], 404)
        self.assertEqual(self.post(f"/api/campaigns/{cid}/people",
                                   {"text": "thief@x.example"})[0], 404)
        self.assertEqual(self.post(f"/api/campaigns/{cid}/people/preview",
                                   {"csv": "Email\nx@y.example\n"})[0], 404)
        self.assertEqual(self.post(f"/api/campaigns/{cid}/people/import", {
            "csv": "Email\nx@y.example\n", "has_header": True,
            "mapping": [{"index": 0, "target": "email", "name": ""}]})[0], 404)
        self.assertEqual(self.post(f"/api/campaigns/{cid}/preview",
                                   {"subject": "Hi", "body": "b"})[0], 404)
        # Own campaign: another member's contact id is not_found.
        own = self._campaign("Theirs")
        r = self.post(f"/api/campaigns/{own}/people",
                      {"contact_ids": [first_contact]})[1]
        self.assertEqual(r["skipped"]["not_found"], 1)
        self.post(f"/api/campaigns/{own}/people", {"text": "second@x.example"})
        self.assertEqual(self.get(f"/api/campaigns/{own}/people")[1]["total"], 1)
        self.cookie = first_cookie
        self.assertEqual(self.get(f"/api/campaigns/{cid}/people")[1]["total"], 0)
        self.assertEqual([c["email"] for c in
                          self.get("/api/contacts")[1]["contacts"]],
                         ["first@x.example"])

    def test_csv_validation_errors_and_limits(self):
        cid = self._campaign()
        base = "Email,Pain\nx@y.example,z\n"
        bad_maps = [
            [],
            [{"index": 5, "target": "email", "name": ""}],
            [{"index": 0, "target": "email", "name": ""},
             {"index": 1, "target": "email", "name": ""}],
            [{"index": 0, "target": "email", "name": ""},
             {"index": 1, "target": "what", "name": ""}],
            [{"index": 0, "target": "email", "name": ""},
             {"index": 1, "target": "custom", "name": "Bad Name"}],
            [{"index": 0, "target": "email", "name": ""},
             {"index": 1, "target": "custom", "name": "company_name"}],
            [{"index": 0, "target": "email", "name": ""},
             {"index": 1, "target": "custom", "name": "pain"},
             {"index": 0, "target": "custom", "name": "pain"}],
        ]
        for mapping in bad_maps:
            status, body, _, _ = self.post(f"/api/campaigns/{cid}/people/import", {
                "csv": base, "has_header": True, "mapping": mapping})
            self.assertEqual(status, 400, (mapping, body))
            self.assertIn("error", body)
        too_many = "Email\n" + "".join(f"p{i}@x.example\n" for i in range(5001))
        self.assertEqual(self.post(f"/api/campaigns/{cid}/people/preview",
                                   {"csv": too_many})[0], 400)
        cols = ",".join(f"c{i}" for i in range(201))
        self.assertEqual(self.post(f"/api/campaigns/{cid}/people/preview", {
            "csv": cols + "\n" + ",".join("x" for _ in range(201)) + "\n"})[0], 400)
        big = "Email\n" + "a" * (2 * 1024 * 1024 + 10)
        status, body, _, _ = self.post(f"/api/campaigns/{cid}/people/preview",
                                       {"csv": big})
        self.assertEqual(status, 413, body)

    def test_large_body_limit_on_new_routes_signed_in_only(self):
        cid = self._campaign()
        pad = "a" * 1_200_000
        preview_csv = "Email,Notes\nx@y.example," + pad + "\n"
        self.assertEqual(self.post(f"/api/campaigns/{cid}/people/preview",
                                   {"csv": preview_csv})[0], 200)
        self.assertEqual(self.post(f"/api/campaigns/{cid}/people", {
            "text": "x" * 1_200_000})[0], 200)
        import_csv = "Email,Notes\ny@y.example," + pad + "\n"
        status, out, _, _ = self.post(f"/api/campaigns/{cid}/people/import", {
            "csv": import_csv, "has_header": True,
            "mapping": [{"index": 0, "target": "email", "name": ""},
                        {"index": 1, "target": "skip", "name": ""}]})
        self.assertEqual(status, 200, out)
        # Signed out: the ordinary 1 MiB limit applies (413 before auth).
        self.cookie = None
        status, out, _, _ = self.post(f"/api/campaigns/{cid}/people/preview",
                                      {"csv": preview_csv})
        self.assertEqual(status, 413, out)
        self.assertIn("1024 KiB", out["error"])

    def test_preview_sample_person_and_history_in_plain_words(self):
        cid = self._campaign("History Camp")
        status, p, _, _ = self.post(f"/api/campaigns/{cid}/preview", {
            "subject": "Hi {{first_name}}", "body": "At {{company}}"})
        self.assertEqual(status, 200, p)
        self.assertTrue(p["contact_name"])
        self.assertIn("@", p["email"])
        self.assertEqual(p["subject"], "Hi " + p["contact_name"].split()[0])
        r = self.post(f"/api/campaigns/{cid}/people",
                      {"text": "Ana Cruz <ana@x.example>"})[1]
        ct = self.get("/api/contacts")[1]["contacts"][0]["id"]
        camp_hist = self.get(f"/api/campaigns/{cid}/history")[1]["entries"]
        self.assertTrue(any(e["text"] == "Added to campaign" and "Ana Cruz" in e["detail"]
                            for e in camp_hist), camp_hist)
        ct_hist = self.get(f"/api/contacts/{ct}/history")[1]["entries"]
        self.assertTrue(any(e["text"] == "Added to campaign" and
                            "History Camp" in e["detail"] for e in ct_hist), ct_hist)

    def test_own_people_routes_never_widen_after_delete_or_removal(self):
        inside = self._contact("In", "in@x.example")
        self._contact("Out", "out@x.example")
        cid = self._campaign("Own", steps=[
            {"subject": "One {{first_name}}", "body": "b"},
            {"subject": "Two", "body": "b", "wait_days": 0}])
        self.assertEqual(self.request("PUT", f"/api/campaigns/{cid}", {
            "quiet_start": "00:00", "quiet_end": "00:00"})[0], 200)
        self.post(f"/api/campaigns/{cid}/people", {"contact_ids": [inside]})
        gen = self.post(f"/api/campaigns/{cid}/generate", {})[1]
        self.assertEqual(gen["created"], 1)
        rev = self.post(f"/api/campaigns/{cid}/review", {})[1]
        self.assertEqual((rev["drafted"], {x["recipient"] for x in rev["items"]}),
                         (0, {"in@x.example"}))
        res = self.post(f"/api/campaigns/{cid}/approve-send",
                        {"live": False, "auto": True})[1]
        self.assertEqual(res["sent"], 1)
        msgs = self.get(f"/api/messages?campaign_id={cid}")[1]["messages"]
        self.assertEqual({m["email"] for m in msgs}, {"in@x.example"})
        # Delete the only added contact: own_people stays, nobody else is drafted.
        self.assertEqual(
            self.request("DELETE", f"/api/contacts/{inside}")[0], 200)
        self.assertIs(self.get(f"/api/campaigns/{cid}")[1]["own_people"], True)
        self.assertEqual(
            self.post(f"/api/campaigns/{cid}/generate", {})[1]["created"], 0)
        rev2 = self.post(f"/api/campaigns/{cid}/review", {})[1]
        self.assertEqual((rev2["drafted"], rev2["items"]), (0, []))
        # Removing a directly added person also never widens to the outside contact.
        self.assertEqual(self.post(f"/api/campaigns/{cid}/people", {
            "text": "in2@x.example"})[1]["added"], 1)
        in2 = next(c["id"] for c in self.get("/api/contacts")[1]["contacts"]
                   if c["email"] == "in2@x.example")
        self.assertEqual(self.request(
            "DELETE", f"/api/campaigns/{cid}/people/{in2}")[:2],
            (200, {"stopped": 0}))
        self.assertEqual(self.post(f"/api/campaigns/{cid}/generate", {
            "step_number": 1})[1]["created"], 0)
        rev3 = self.post(f"/api/campaigns/{cid}/review", {})[1]
        self.assertEqual((rev3["drafted"], rev3["items"]), (0, []))
        self.assertFalse(any(
            m["email"] == "out@x.example" for m in
            self.get(f"/api/messages?campaign_id={cid}")[1]["messages"]))
        # Explicit audience "all" is the only way to widen.
        allg = self.post(f"/api/campaigns/{cid}/generate", {
            "step_number": 1, "audience": "all"})[1]
        self.assertEqual(allg["created"], 1)
        self.assertEqual({m["email"] for m in
                          self.get(f"/api/messages?campaign_id={cid}")[1]["messages"]},
                         {"out@x.example"})

    def test_new_routes_require_sign_in(self):
        cid = self._campaign()
        ct = self._contact("A", "a@x.example")
        self.post(f"/api/campaigns/{cid}/people", {"contact_ids": [ct]})
        self.cookie = None
        paths = [
            ("GET", f"/api/campaigns/{cid}/people", None),
            ("POST", f"/api/campaigns/{cid}/people", {"text": "x@y.example"}),
            ("POST", f"/api/campaigns/{cid}/people/preview",
             {"csv": "Email\nx@y.example\n"}),
            ("POST", f"/api/campaigns/{cid}/people/import", {
                "csv": "Email\nx@y.example\n", "has_header": True,
                "mapping": [{"index": 0, "target": "email", "name": ""}]}),
            ("POST", f"/api/campaigns/{cid}/preview",
             {"subject": "Hi", "body": "b"}),
            ("DELETE", f"/api/campaigns/{cid}/people/{ct}", None),
            ("POST", f"/api/campaigns/{cid}/people/{ct}/add-back", {}),
        ]
        for method, path, payload in paths:
            status, body, _, _ = self.request(method, path, body=payload)
            self.assertEqual(status, 401, (method, path, body))
            self.assertIn("authentication", body["error"].lower())

    def test_two_members_cannot_match_or_change_contacts_and_companies(self):
        co = self.post("/api/companies", {
            "name": "Shared Co", "domain": "shared.example",
            "website": "https://shared.example", "industry": "Retail"})[1]["id"]
        ct = self._contact("Secret", "secret@x.example", company_id=co,
                           title="CEO")
        self.request("PUT", f"/api/contacts/{ct}", {
            "custom": {"secret_note": "alpha"}})
        cid = self._campaign("Mine")
        self.post(f"/api/campaigns/{cid}/people", {"contact_ids": [ct]})
        a_cookie = self.cookie
        _, _, headers, _ = self.post("/api/auth/register", {
            "email": "other@example.com", "password": "test-password-123"})
        self.cookie = self._cookie_from(headers)
        b_cookie = self.cookie
        # B sees none of A's contacts or companies.
        self.assertEqual(self.get("/api/contacts")[1]["contacts"], [])
        self.assertEqual(self.get("/api/companies")[1]["companies"], [])
        # B cannot read, change or delete A's contact or company.
        self.assertEqual(self.get(f"/api/contacts/{ct}")[0], 404)
        self.assertEqual(self.request("PUT", f"/api/contacts/{ct}", {
            "first_name": "Hacked", "custom": {"secret_note": "stolen"}})[0], 404)
        self.assertIn(self.request("DELETE", f"/api/contacts/{ct}")[0], (200, 404))
        self.assertEqual(self.get(f"/api/companies/{co}")[0], 404)
        self.assertEqual(self.request("PUT", f"/api/companies/{co}", {
            "name": "Hacked"})[0], 404)
        # Previewing with A's contact id on B's own campaign finds nothing.
        own = self._campaign("Own")
        self.assertEqual(self.post(f"/api/campaigns/{own}/preview", {
            "subject": "Hi", "body": "b", "contact_id": ct})[0], 404)
        # B imports the same email/company into B's campaign: never matches A.
        csv_text = ("Email,First Name,Company,Website\n"
                    "secret@x.example,Changed,Shared Co,https://shared.example\n")
        mapping = [
            {"index": 0, "target": "email", "name": ""},
            {"index": 1, "target": "first_name", "name": ""},
            {"index": 2, "target": "company_name", "name": ""},
            {"index": 3, "target": "company_website", "name": ""},
        ]
        status, body, _, _ = self.post(f"/api/campaigns/{own}/people/import", {
            "csv": csv_text, "has_header": True, "mapping": mapping})
        self.assertIn(status, (200, 409), body)
        # A's records and campaign audience are untouched.
        self.cookie = a_cookie
        a_ct = self.get(f"/api/contacts/{ct}")[1]
        self.assertEqual((a_ct["first_name"], a_ct["title"], a_ct["company_id"],
                          a_ct["custom"]),
                         ("Secret", "CEO", co, {"secret_note": "alpha"}))
        a_co = self.get(f"/api/companies/{co}")[1]
        self.assertEqual((a_co["name"], a_co["website"], a_co["industry"]),
                         ("Shared Co", "https://shared.example", "Retail"))
        ov = self.get(f"/api/campaigns/{cid}/people")[1]
        self.assertEqual([(p["contact_id"], p["first_name"], p["email"])
                          for p in ov["people"]],
                         [(ct, "Secret", "secret@x.example")])
        self.cookie = b_cookie
        if status == 200:
            b_ct = next(c for c in self.get("/api/contacts")[1]["contacts"]
                        if c["email"] == "secret@x.example")
            self.assertNotEqual(b_ct["id"], ct)
            self.assertEqual(b_ct["first_name"], "Changed")
            self.assertNotEqual(b_ct["company_id"], co)
            b_co = self.get(f"/api/companies/{b_ct['company_id']}")[1]
            self.assertEqual((b_co["name"], b_co["website"]),
                             ("Shared Co", "https://shared.example"))
        else:
            self.assertEqual(self.get("/api/contacts")[1]["contacts"], [])
            self.assertEqual(self.get("/api/companies")[1]["companies"], [])
            self.assertIn("just added", body["error"])

    def test_mapping_validation_messages_and_nothing_written(self):
        import sqlite3
        cid = self._campaign("Validation")
        imp = f"/api/campaigns/{cid}/people/import"
        ppl = f"/api/campaigns/{cid}/people"
        prv = f"/api/campaigns/{cid}/preview"
        base_csv = "Email,Pain\nx@y.example,z\n"
        base = {"csv": base_csv, "has_header": True}
        three_csv = "Email,Pain,Other\nx@y.example,z,w\n"
        custom51 = ["Email"] + [f"C{i}" for i in range(51)]
        csv51 = (",".join(custom51) + "\n"
                 + ",".join(["x@y.example"] + ["v"] * 51) + "\n")
        map51 = ([{"index": 0, "target": "email", "name": ""}]
                 + [{"index": i + 1, "target": "custom", "name": f"v{i}"}
                    for i in range(51)])
        cols201 = ",".join(f"c{i}" for i in range(201))
        csv201 = cols201 + "\n" + ",".join(["x"] * 201) + "\n"
        csv5001 = "Email\n" + "".join(f"p{i}@x.example\n" for i in range(5001))
        big = "Email\n" + "a" * (2 * 1024 * 1024 + 10)
        email_map = [{"index": 0, "target": "email", "name": ""}]
        cases = [
            ("no mapping key", imp, {"csv": base_csv}, 400, "mapping"),
            ("mapping not list", imp, {**base, "mapping": "bad"}, 400, "list"),
            ("mapping item not object", imp, {**base, "mapping": ["bad"]},
             400, "object"),
            ("mapping index string", imp, {**base, "mapping": [
                {"index": "0", "target": "email", "name": ""}]}, 400, "integer"),
            ("mapping index bool", imp, {**base, "mapping": [
                {"index": True, "target": "email", "name": ""}]}, 400, "integer"),
            ("mapping index range", imp, {**base, "mapping": [
                {"index": 0, "target": "email", "name": ""},
                {"index": -1, "target": "custom", "name": "x"}]},
             400, "out of range"),
            ("mapping duplicate index", imp, {**base, "mapping": [
                {"index": 0, "target": "email", "name": ""},
                {"index": 0, "target": "custom", "name": "x"}]},
             400, "mapped twice"),
            ("mapping unknown target", imp, {**base, "mapping": [
                {"index": 0, "target": "email", "name": ""},
                {"index": 1, "target": "nonsense", "name": ""}]},
             400, "unknown import field"),
            ("custom name empty", imp, {**base, "mapping": [
                {"index": 0, "target": "email", "name": ""},
                {"index": 1, "target": "custom", "name": ""}]},
             400, "empty"),
            ("custom name uppercase", imp, {**base, "mapping": [
                {"index": 0, "target": "email", "name": ""},
                {"index": 1, "target": "custom", "name": "Bad Name"}]},
             400, "lowercase"),
            ("custom name long", imp, {**base, "mapping": [
                {"index": 0, "target": "email", "name": ""},
                {"index": 1, "target": "custom", "name": "a" * 41}]},
             400, "40"),
            ("custom name reserved", imp, {**base, "mapping": [
                {"index": 0, "target": "email", "name": ""},
                {"index": 1, "target": "custom", "name": "email"}]},
             400, "reserved"),
            ("custom name twice", imp, {
                "csv": three_csv, "has_header": True, "mapping": [
                    {"index": 0, "target": "email", "name": ""},
                    {"index": 1, "target": "custom", "name": "pain"},
                    {"index": 2, "target": "custom", "name": "pain"}]},
             400, "used twice"),
            ("missing email column", imp, {**base, "mapping": [
                {"index": 1, "target": "custom", "name": "pain"}]},
             400, "choose a column for email"),
            ("too many custom columns", imp, {
                "csv": csv51, "has_header": True, "mapping": map51},
             400, "at most 50"),
            ("has_header not bool", imp, {**base, "has_header": "yes",
                                          "mapping": email_map},
             400, "true or false"),
            ("csv not string", imp, {"csv": 5, "mapping": email_map},
             400, "csv"),
            ("csv missing", imp, {"mapping": email_map}, 400, "csv"),
            ("too many columns", imp, {"csv": csv201, "has_header": True,
                                       "mapping": email_map}, 400, "200"),
            ("too many rows", imp, {"csv": csv5001, "has_header": True,
                                    "mapping": email_map}, 400, "5,000"),
            ("too many bytes", imp, {"csv": big, "has_header": True,
                                     "mapping": email_map}, 413, "2 MiB"),
            ("preview csv missing", f"/api/campaigns/{cid}/people/preview",
             {}, 400, "csv"),
            ("preview csv not string", f"/api/campaigns/{cid}/people/preview",
             {"csv": 5}, 400, "csv"),
            ("people both inputs", ppl, {"contact_ids": [1], "text": "a@b.co"},
             400, "either"),
            ("people no input", ppl, {}, 400, "required"),
            ("contact_ids not list", ppl, {"contact_ids": "all"}, 400,
             "contact_ids"),
            ("contact_ids empty", ppl, {"contact_ids": []}, 400, "contact_ids"),
            ("contact_ids bool", ppl, {"contact_ids": [True]}, 400,
             "contact_ids"),
            ("text not string", ppl, {"text": 5}, 400, "text"),
            ("dry_run not bool", ppl, {"text": "a@b.co", "dry_run": "yes"},
             400, "dry_run"),
            ("skip flag not bool", ppl, {"text": "a@b.co",
                                         "skip_other_campaigns": 1},
             400, "skip_other_campaigns"),
            ("preview subject not string", prv, {"subject": 5, "body": "b"},
             400, "subject"),
            ("preview body not string", prv, {"subject": "s", "body": 5},
             400, "subject"),
            ("preview contact id not int", prv, {
                "subject": "s", "body": "b", "contact_id": "1"},
             400, "contact_id"),
        ]
        conn = sqlite3.connect(self.db_path)
        try:
            before = tuple(conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                           for t in ("contacts", "companies", "campaign_people",
                                     "messages", "events"))
        finally:
            conn.close()
        for label, path, payload, expected_status, needle in cases:
            status, body, _, _ = self.post(path, payload)
            self.assertEqual(status, expected_status, (label, body))
            self.assertIsInstance(body, dict, label)
            self.assertIsInstance(body.get("error"), str, (label, body))
            self.assertIn(needle.lower(), body["error"].lower(), (label, body))
        conn = sqlite3.connect(self.db_path)
        try:
            after = tuple(conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                          for t in ("contacts", "companies", "campaign_people",
                                    "messages", "events"))
        finally:
            conn.close()
        self.assertEqual(before, after)

    def test_contact_custom_limits_and_names(self):
        ct = self._contact("Cus", "cus@x.example")
        custom100 = {f"v{i}": "x" for i in range(100)}
        status, _, _, _ = self.request("PUT", f"/api/contacts/{ct}", {
            "custom": custom100})
        self.assertEqual(status, 200)
        self.assertEqual(len(self.get(f"/api/contacts/{ct}")[1]["custom"]), 100)
        for bad in ({"extra": "x"}, {"a" * 41: "x"}, {"Bad-Name": "x"},
                    {"first_name": "x"}):
            status, body, _, _ = self.request(
                "PUT", f"/api/contacts/{ct}", {"custom": bad})
            self.assertEqual(status, 400, (bad, body))
            self.assertTrue(body.get("error"))
        got = self.get(f"/api/contacts/{ct}")[1]["custom"]
        self.assertEqual(len(got), 100)


class ContactsListApiTest(ServerTestBase):
    """GET /api/contacts: bigger default page, limit guard, brief fields,
    no custom in lists (but custom on the single contact), member isolation."""

    def test_more_than_1000_returned_brief_fields_custom_and_limits(self):
        import sqlite3
        from outreach import db as dbmod
        ct = self.post("/api/contacts", {
            "first_name": "Cus", "email": "cus@x.example"})[1]["id"]
        self.request("PUT", f"/api/contacts/{ct}", {
            "custom": {"pain_point": "late invoices"}})
        conn = sqlite3.connect(self.db_path)
        rows = [(f"Bulk{i:04}", f"bulk{i}@x.example", "member@example.com")
                for i in range(1100)]
        dbmod.insert_many(conn, "contacts", "first_name,email,owner_email", rows)
        conn.commit()
        conn.close()
        status, body, _, _ = self.get("/api/contacts")
        self.assertEqual(status, 200, body)
        self.assertEqual(len(body["contacts"]), 1101)
        self.assertTrue(all("custom" not in c for c in body["contacts"]))
        status, brief, _, _ = self.get("/api/contacts?brief=1&limit=20000")
        self.assertEqual(status, 200, brief)
        self.assertEqual(len(brief["contacts"]), 1101)
        keys = {"id", "first_name", "last_name", "email", "email_status",
                "company_name"}
        self.assertTrue(all(set(c) == keys for c in brief["contacts"]))
        status, limited, _, _ = self.get("/api/contacts?limit=5")
        self.assertEqual((status, len(limited["contacts"])), (200, 5))
        for bad in ("0", "20001", "-1", "abc", "1.5"):
            status, out, _, _ = self.get(f"/api/contacts?limit={bad}")
            self.assertEqual(status, 400, (bad, out))
            self.assertIn("limit", out["error"].lower())
        status, single, _, _ = self.get(f"/api/contacts/{ct}")
        self.assertEqual(status, 200, single)
        self.assertEqual(single["custom"], {"pain_point": "late invoices"})

    def test_brief_list_is_member_scoped(self):
        self.post("/api/contacts", {"first_name": "First", "email": "first@x.example"})
        _, _, headers, _ = self.post("/api/auth/register", {
            "email": "other@example.com", "password": "test-password-123"})
        self.cookie = self._cookie_from(headers)
        status, body, _, _ = self.get("/api/contacts?brief=1")
        self.assertEqual((status, body["contacts"]), (200, []))
        self.post("/api/contacts", {"first_name": "Second", "email": "second@x.example"})
        status, body, _, _ = self.get("/api/contacts?brief=1")
        self.assertEqual(status, 200)
        self.assertEqual([c["email"] for c in body["contacts"]], ["second@x.example"])
        self.assertEqual(set(body["contacts"][0]), {
            "id", "first_name", "last_name", "email", "email_status", "company_name"})

    def test_default_contact_page_is_5000(self):
        import sqlite3
        from outreach import db as dbmod
        conn = sqlite3.connect(self.db_path)
        rows = [(f"Bulk{i:04}", f"bulk{i}@x.example", "member@example.com")
                for i in range(5001)]
        dbmod.insert_many(conn, "contacts", "first_name,email,owner_email", rows)
        conn.commit()
        conn.close()
        status, body, _, _ = self.get("/api/contacts")
        self.assertEqual((status, len(body["contacts"])), (200, 5000))
        self.assertTrue(all("custom" not in c for c in body["contacts"]))
        status, more, _, _ = self.get("/api/contacts?limit=20000")
        self.assertEqual((status, len(more["contacts"])), (200, 5001))
        status, brief, _, _ = self.get("/api/contacts?brief=1&limit=20000")
        self.assertEqual((status, len(brief["contacts"])), (200, 5001))


class ReviewRound1ServerTest(ServerTestBase):
    """Review round 1 server-level rules."""

    def test_empty_first_name_allowed_only_with_email(self):
        status, body, _, _ = self.post("/api/contacts", {"email": "noname@x.example"})
        self.assertEqual(status, 200, body)
        ct = body["id"]
        self.assertEqual(self.get(f"/api/contacts/{ct}")[1]["first_name"], "")
        self.assertEqual(self.post("/api/contacts", {})[0], 400)
        self.assertEqual(self.post("/api/contacts", {"first_name": ""})[0], 400)
        # Update: empty first name is accepted when the contact has an email.
        status, _, _, _ = self.request(
            "PUT", f"/api/contacts/{ct}", {"first_name": "Ana"})
        self.assertEqual(status, 200)
        status, _, _, _ = self.request(
            "PUT", f"/api/contacts/{ct}", {"first_name": ""})
        self.assertEqual(status, 200)
        self.assertEqual(self.get(f"/api/contacts/{ct}")[1]["first_name"], "")
        # Without an email a first name is still required.
        status, body, _, _ = self.post("/api/contacts", {
            "first_name": "NoMail"})
        self.assertEqual(status, 200, body)
        nomail = body["id"]
        status, out, _, _ = self.request(
            "PUT", f"/api/contacts/{nomail}", {"first_name": ""})
        self.assertEqual(status, 400, out)
        self.assertEqual(self.get(f"/api/contacts/{nomail}")[1]["first_name"], "NoMail")
        # Clearing the email on a nameless contact is refused too.
        status, out, _, _ = self.request(
            "PUT", f"/api/contacts/{ct}", {"email": ""})
        self.assertEqual(status, 400, out)

    def test_pasted_text_limits_over_http(self):
        cid = self.post("/api/campaigns", {"name": "C"})[1]["id"]
        people = "\n".join(f"p{i}@x.example" for i in range(5001))
        status, body, _, _ = self.post(f"/api/campaigns/{cid}/people",
                                       {"text": people})
        self.assertEqual(status, 400, body)
        self.assertIn("5,000", body["error"])
        big = "a" * (2 * 1024 * 1024 + 10)
        status, body, _, _ = self.post(f"/api/campaigns/{cid}/people",
                                       {"text": big})
        self.assertEqual(status, 413, body)
