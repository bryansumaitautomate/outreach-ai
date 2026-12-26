"""Replies: signed reply addresses, Resend receiving domains, polling and
storage, stopping follow-ups before sending, copy forwarding, isolation and
the replies API. Resend's HTTP API is replaced by a small in-memory fake; no
real network call happens and every stub is restored."""
from __future__ import annotations

import json
import sqlite3
import time
import unittest
import urllib.parse
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from unittest import mock

from tests import test_server

from outreach import (api, config, db as dbmod, inbox, mailboxes, migrations,
                      models, msgid, providers, replies, secrets, worker)

UTC = timezone.utc


def _now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def _ago(**kw) -> str:
    return (datetime.now(UTC) - timedelta(**kw)).replace(microsecond=0).isoformat()


class FakeResend:
    """Small in-memory Resend: domains, received list (newest first, paging via
    after/has_more), received get, and send. Records every HTTP call."""

    def __init__(self):
        self.domains = {}
        self.received = []             # newest-first list items
        self.details = {}              # received id -> full detail
        self.calls = []
        self.send_calls = []
        self.list_calls = []
        self.on_call = None            # fn(method, path, qs, body, headers, key)
        self.on_send = None            # fn(payload, headers)
        self.get_failures = {}         # id -> (status, payload) or exception
        self.new_domain_status = "verified"
        self._next_domain = 0
        self._next_send = 0

    def add_domain(self, name, id=None, status="verified", capabilities=None,
                   records=None, region="us-east-1"):
        if id is None:
            self._next_domain += 1
            id = f"dom{self._next_domain}"
        d = {"id": id, "name": name, "status": status,
             "capabilities": capabilities if capabilities is not None
             else {"sending": "enabled", "receiving": "disabled"},
             "records": records if records is not None else [],
             "region": region}
        self.domains[id] = d
        return d

    def _records_for(self, name, body):
        caps = (body or {}).get("capabilities")
        receiving = isinstance(caps, dict) and \
            str(caps.get("receiving") or "").lower() == "enabled"
        st = "verified" if self.new_domain_status == "verified" else "pending"
        if receiving:
            return [{"record": "Receiving", "type": "MX", "name": name,
                     "value": "mx.resend.test", "ttl": "Auto",
                     "priority": 10, "status": st}]
        return [{"record": "DKIM", "type": "TXT",
                 "name": "resend._domainkey." + name, "value": "p=k",
                 "ttl": "Auto", "status": st}]

    def add_received(self, detail, list_item=None, newest=True):
        detail = dict(detail)
        rid = str(detail["id"])
        if list_item is None:
            list_item = {k: detail[k] for k in
                         ("id", "created_at", "to", "cc", "received_for",
                          "from", "subject", "attachments") if k in detail}
            list_item["id"] = detail["id"]
        else:
            list_item = dict(list_item)
        self.details[rid] = detail
        if newest:
            self.received.insert(0, list_item)
        else:
            self.received.append(list_item)
        return detail

    def _http(self, method, url, headers, body=None, _opener=None):
        parts = urllib.parse.urlsplit(url)
        path = parts.path
        qs = urllib.parse.parse_qs(parts.query)
        auth = headers.get("Authorization") or headers.get("authorization") or ""
        key = auth[7:] if auth.lower().startswith("bearer ") else auth
        self.calls.append({"method": method, "url": url, "path": path,
                           "query": qs, "headers": dict(headers),
                           "body": body, "key": key})
        if self.on_call:
            res = self.on_call(method, path, qs, body, headers, key)
            if res is not None:
                return res
        segs = [urllib.parse.unquote(s) for s in path.strip("/").split("/") if s]

        if method == "GET" and path == "/domains":
            return 200, {"data": [dict(d) for d in self.domains.values()]}

        if method == "POST" and path == "/domains":
            name = (body or {}).get("name") or ""
            caps = (body or {}).get("capabilities")
            if caps is None:
                caps = {"sending": "enabled", "receiving": "disabled"}
            d = self.add_domain(name, status=self.new_domain_status,
                                capabilities=dict(caps),
                                records=self._records_for(name, body),
                                region=(body or {}).get("region") or "us-east-1")
            return 200, dict(d)

        if len(segs) >= 2 and segs[0] == "domains":
            did = segs[1]
            d = self.domains.get(did)
            if d is None:
                return 404, {"message": "domain not found"}
            if len(segs) == 2 and method == "GET":
                return 200, dict(d)
            if len(segs) == 2 and method == "PATCH":
                caps = (body or {}).get("capabilities")
                if isinstance(caps, dict):
                    merged = dict(d.get("capabilities") or {})
                    merged.update(caps)
                    d["capabilities"] = merged
                return 200, dict(d)
            if len(segs) == 3 and segs[2] == "verify" and method == "POST":
                return 200, {"id": did, "status": d.get("status")}
            return 404, {"message": "not found"}

        if method == "GET" and path == "/emails/receiving":
            after = (qs.get("after") or [None])[0]
            limit = int((qs.get("limit") or ["100"])[0])
            self.list_calls.append({"after": after, "limit": limit})
            start = 0
            if after not in (None, ""):
                ids = [str(e.get("id")) for e in self.received]
                if str(after) in ids:
                    start = ids.index(str(after)) + 1
                else:
                    start = len(self.received)
            page = self.received[start:start + limit]
            has_more = start + limit < len(self.received)
            return 200, {"data": [dict(e) for e in page],
                         "has_more": bool(has_more)}

        if method == "GET" and len(segs) >= 3 and \
                segs[0] == "emails" and segs[1] == "receiving":
            rid = segs[2]
            failure = self.get_failures.get(rid)
            if failure is not None:
                if isinstance(failure, tuple):
                    return failure
                raise failure
            detail = self.details.get(rid)
            if detail is None:
                for e in self.received:
                    if str(e.get("id")) == rid:
                        detail = e
                        break
            if detail is None:
                return 404, {"message": "email not found"}
            return 200, dict(detail)

        if method == "POST" and path == "/emails":
            payload = dict(body or {})
            self.send_calls.append({"payload": payload,
                                    "headers": dict(headers)})
            if self.on_send:
                res = self.on_send(payload, headers)
                if res is not None:
                    return res
            self._next_send += 1
            return 200, {"id": f"send{self._next_send}"}

        return 404, {"message": f"unhandled {method} {path}"}


class RepliesCase(unittest.TestCase):
    """In-memory DB + a fake Resend wired beneath providers._http."""

    def setUp(self):
        self.conn = dbmod.connect(":memory:")
        self.addCleanup(self.conn.close)
        models.set_actor(None)
        self.addCleanup(models.set_actor, None)
        self.fake = FakeResend()
        self._orig_http = providers._http
        providers._http = self.fake._http
        self.addCleanup(lambda: setattr(providers, "_http", self._orig_http))

    @contextmanager
    def _unscoped(self):
        old = models.current_actor()
        models.set_actor(None)
        try:
            yield
        finally:
            models.set_actor(old)

    def _secret_ref(self, key="re_test_secret_123"):
        ref = secrets.new_ref("dom")
        secrets.put(self.conn, ref, json.dumps({"api_key": key}))
        return ref

    def _add_domain(self, owner="owner@example.com", domain="acme.test",
                    provider="resend", provider_status="verified",
                    reply_on=True, reply_status="verified", reply_domain=None,
                    forward_to="", from_email=None, from_name="Acme",
                    key="re_test_secret_123", reply_records=None,
                    reply_checked_at=None, reply_error=None,
                    reply_remote_id=None, provider_remote_id="rd1"):
        ref = self._secret_ref(key) if key is not None else None
        if reply_domain is None and reply_on:
            reply_domain = "reply." + domain
        cur = self.conn.execute(
            "INSERT INTO sending_domains (domain, role, owner_email, provider, "
            "provider_secret_ref, provider_remote_id, provider_status, "
            "provider_region, from_email, from_name, reply_domain, "
            "reply_remote_id, reply_status, reply_records, reply_forward_to, "
            "reply_checked_at, reply_error) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (domain, "sending", owner, provider, ref, provider_remote_id,
             provider_status, "us-east-1", from_email or f"hi@{domain}",
             from_name, reply_domain, reply_remote_id,
             reply_status if reply_on else None,
             json.dumps(reply_records) if reply_records is not None else None,
             forward_to if reply_on else None, reply_checked_at,
             reply_error))
        dbmod.safe_commit(self.conn)
        return int(cur.lastrowid)

    def _domain_row(self, domain_id):
        return dict(self.conn.execute(
            "SELECT * FROM sending_domains WHERE id=?", (domain_id,)).fetchone())

    def _contact(self, email, first="Pat", last="Person"):
        row = self.conn.execute("SELECT id FROM contacts WHERE email=?",
                                (email,)).fetchone()
        if row is not None:
            return int(row[0])
        cur = self.conn.execute(
            "INSERT INTO contacts (first_name, last_name, email, email_status, "
            "owner_email) VALUES (?,?,?,?,?)",
            (first, last, email, "valid", None))
        dbmod.safe_commit(self.conn)
        return int(cur.lastrowid)

    def _campaign(self, owner="owner@example.com", name="Camp", steps=None,
                  status="active", from_email=None):
        with self._unscoped():
            camp = models.create_campaign(self.conn, {
                "name": name, "status": status, "owner_email": owner,
                "quiet_start": "00:00", "quiet_end": "00:00",
                "from_email": from_email})
            models.set_steps(self.conn, camp, steps or
                             [{"subject": "S1", "body": "Body"}])
        return camp

    def _message_id(self, camp, contact_id, step=1):
        row = self.conn.execute(
            "SELECT id FROM messages WHERE campaign_id=? AND contact_id=? "
            "AND step_number=?", (camp, contact_id, step)).fetchone()
        return int(row[0]) if row else None

    def _generate(self, camp, contact_id, email, step=1, approve=False,
                  send=False, sent_at=None):
        with self._unscoped():
            models.generate_messages(self.conn, camp, contact_ids=[contact_id],
                                     step_number=step)
        mid = self._message_id(camp, contact_id, step)
        if approve:
            rev = int(self.conn.execute(
                "SELECT revision FROM messages WHERE id=?", (mid,)).fetchone()[0])
            with self._unscoped():
                models.approve_message(self.conn, mid, rev, email)
        if send:
            with self._unscoped():
                models.run_send_simulation(self.conn, camp, only_ids={mid})
        if sent_at is not None:
            self.conn.execute("UPDATE messages SET sent_at=? WHERE id=?",
                              (sent_at, mid))
            dbmod.safe_commit(self.conn)
        return mid

    def _reply_item(self, mid, reply_domain, rid, *, sender="pat@client.test",
                    sender_name="Pat", subject="Re: Hi", text="Yes please",
                    html=None, headers=None, created_at=None, to=None,
                    from_value=None, attachments=None):
        addr = msgid.reply_address(mid, reply_domain)
        detail = {
            "id": rid,
            "created_at": created_at or _now_iso(),
            "to": to if to is not None else [addr],
            "from": (from_value if from_value is not None else
                     {"name": sender_name, "email": sender}),
            "subject": subject,
            "headers": headers or {},
            "attachments": attachments or [],
        }
        if text is not None:
            detail["text"] = text
        if html is not None:
            detail["html"] = html
        self.fake.add_received(detail)
        return detail

    def _check(self, domain_id):
        row = self._domain_row(domain_id)
        return replies.check_domain(self.conn, row, time.monotonic() + 10)

    def _replies(self, owner=None):
        if owner is None:
            rows = self.conn.execute(
                "SELECT * FROM replies ORDER BY id").fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM replies WHERE owner_email=? ORDER BY id",
                (owner,)).fetchall()
        return [dict(r) for r in rows]

    def _insert_reply(self, owner="owner@example.com", *, uid=None,
                      kind="reply", from_email="pat@client.test",
                      from_name="Pat", reply_to=None, subject="Re: Hi",
                      body="Hello", attachments="[]", received_at=None,
                      forward_to=None, message_id=None, campaign_id=None,
                      contact_id=None, read_at=None, forwarded_at=None,
                      forward_attempts=0, forward_error=None):
        uid = uid or ("test:" + uuid.uuid4().hex)
        cur = self.conn.execute(
            "INSERT INTO replies (owner_email, uid, message_id, campaign_id, "
            "contact_id, kind, from_email, from_name, reply_to, subject, body, "
            "attachments, received_at, read_at, forward_to, forwarded_at, "
            "forward_attempts, forward_error) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (owner, uid, message_id, campaign_id, contact_id, kind,
             from_email, from_name, reply_to, subject, body, attachments,
             received_at or _now_iso(), read_at, forward_to, forwarded_at,
             forward_attempts, forward_error))
        dbmod.safe_commit(self.conn)
        return int(cur.lastrowid)


class SignedAddressTest(unittest.TestCase):
    def test_round_trip_display_name_and_case(self):
        mid = 42
        dom = "reply.acme.test"
        addr = msgid.reply_address(mid, dom)
        self.assertTrue(addr.startswith(f"r-{mid}-"))
        self.assertTrue(addr.endswith("@" + dom))
        self.assertEqual(msgid.from_reply_address([addr], dom), mid)
        self.assertEqual(
            msgid.from_reply_address([f"Pat <{addr}>"], dom), mid)
        upper = addr.upper()
        self.assertEqual(msgid.from_reply_address([upper], dom), mid)
        self.assertEqual(
            msgid.from_reply_address([f"Pat <{upper}>"], dom.upper()), mid)

    def test_rejects_wrong_signature_domain_id_and_message_id_signature(self):
        mid = 7
        dom = "reply.acme.test"
        addr = msgid.reply_address(mid, dom)
        local, _, _ = addr.partition("@")
        # Wrong signature.
        bad = local[:-1] + ("0" if local[-1] != "0" else "1")
        self.assertIsNone(msgid.from_reply_address([bad + "@" + dom], dom))
        # Wrong domain.
        self.assertIsNone(msgid.from_reply_address([addr], "reply.other.test"))
        # Valid signature for another id.
        other = msgid.reply_address(mid + 1, dom)
        other_sig = other.split("-")[-1].split("@")[0]
        self.assertIsNone(msgid.from_reply_address(
            [f"r-{mid}-{other_sig}@{dom}"], dom))
        # A Message-ID signature is domain-separated and cannot sign a reply.
        msg_sig = msgid._sig(mid)
        self.assertIsNone(msgid.from_reply_address(
            [f"r-{mid}-{msg_sig}@{dom}"], dom))
        self.assertIsNone(msgid.from_reply_address(
            [msgid.make(mid)], dom))
        # A reply address is not read as an outbound Message-ID token.
        self.assertEqual(msgid.extract(addr), [])


class SplitAddressTest(unittest.TestCase):
    def test_split_address_table(self):
        good = [
            "Smith, Ann <ann@client.com>",
            "Ann @ Acme <Ann@client.com>",
            "Ann <img src=x> <ann@client.com>",
            '"Smith, Ann" <ann@client.com>',
            "ann@client.com",
        ]
        for raw in good:
            with self.subTest(raw=raw):
                self.assertEqual(replies._split_address(raw)[1],
                                 "ann@client.com")
        bad = [
            "junk",
            "",
            None,
            "a@b.com\r\nBcc: x@y.com",
            "Ann <a@b,c>",
        ]
        for raw in bad:
            with self.subTest(raw=raw):
                self.assertEqual(replies._split_address(raw)[1], "")


class EnableTest(RepliesCase):
    def test_enable_creates_reply_domain_with_receiving_only_and_records(self):
        self.fake.new_domain_status = "pending"
        did = self._add_domain(domain="acme.test", key="re_key_enable_1")
        row = self._domain_row(did)
        res = replies.enable(self.conn, row, "me@owner.test")
        self.assertEqual(res["domain"], "reply.acme.test")
        self.assertEqual(res["status"], "pending")
        self.assertEqual(res["forward_to"], "me@owner.test")
        bodies = [c["body"] for c in self.fake.calls
                  if c["method"] == "POST" and c["path"] == "/domains"]
        self.assertEqual(len(bodies), 1)
        self.assertEqual(bodies[0]["name"], "reply.acme.test")
        self.assertEqual(bodies[0]["capabilities"],
                         {"sending": "disabled", "receiving": "enabled"})
        self.assertTrue(res["records"])
        rec = res["records"][0]
        self.assertEqual(rec["type"], "MX")
        self.assertEqual(rec["status"], "pending")
        saved = self._domain_row(did)
        self.assertEqual(saved["reply_domain"], "reply.acme.test")
        self.assertEqual(saved["reply_status"], "pending")
        self.assertEqual(json.loads(saved["reply_records"]), res["records"])
        self.assertEqual(saved["reply_forward_to"], "me@owner.test")

    def test_enable_adopts_existing_domain_with_patch(self):
        did = self._add_domain(domain="acme.test", reply_on=False)
        existing = self.fake.add_domain(
            "reply.acme.test", id="existing-1", status="partially_verified",
            capabilities={"sending": "disabled", "receiving": "disabled"},
            records=[{"record": "Receiving", "type": "MX",
                      "name": "reply.acme.test", "value": "mx.resend.test",
                      "status": "verified"}])
        row = self._domain_row(did)
        res = replies.enable(self.conn, row, "me@owner.test")
        self.assertEqual(res["status"], "verified")
        self.assertEqual(self._domain_row(did)["reply_remote_id"], existing["id"])
        patches = [c for c in self.fake.calls
                   if c["method"] == "PATCH" and c["path"] == "/domains/existing-1"]
        self.assertEqual(len(patches), 1)
        self.assertEqual(patches[0]["body"],
                         {"capabilities": {"receiving": "enabled"}})
        self.assertEqual(
            [c for c in self.fake.calls
             if c["method"] == "POST" and c["path"] == "/domains"], [])

    def test_enable_refuses_non_resend_and_unverified(self):
        did = self._add_domain(domain="post.test", provider="postmark")
        with self.assertRaises(replies.ReplyError) as cm:
            replies.enable(self.conn, self._domain_row(did), "")
        self.assertIn("Resend", str(cm.exception))
        did2 = self._add_domain(domain="wait.test", provider="resend",
                                provider_status="pending")
        with self.assertRaises(replies.ReplyError) as cm:
            replies.enable(self.conn, self._domain_row(did2), "")
        self.assertIn("Verify", str(cm.exception))
        self.assertEqual(self.fake.calls, [])

    def test_sending_only_key_and_domain_limit_errors_are_distinct_and_redacted(self):
        key = "re_sending_only_SECRET_9"
        did = self._add_domain(domain="only.test", key=key)

        def sending_only(method, path, qs, body, headers, k):
            if k == key:
                return 401, {"name": "restricted_api_key",
                             "message": "This API key is restricted to sending only"}
            return None
        self.fake.on_call = sending_only
        with self.assertRaises(replies.ReplyError) as cm:
            replies.enable(self.conn, self._domain_row(did), "me@owner.test")
        auth_msg = str(cm.exception)
        self.assertEqual(auth_msg, replies._REPLY_TEXTS["auth"])
        self.assertIn("Full access", auth_msg)
        self.assertNotIn(key, auth_msg)

        # Domain-limit 403: a 4xx message from Resend is shown (redacted).
        key2 = "re_domain_limit_SECRET_8"
        did2 = self._add_domain(domain="limit.test", key=key2)

        def limit(method, path, qs, body, headers, k):
            if method == "POST" and path == "/domains":
                return 403, {"message": f"Domain limit reached for {k}"}
            return None
        self.fake.on_call = limit
        with self.assertRaises(replies.ReplyError) as cm:
            replies.enable(self.conn, self._domain_row(did2), "me@owner.test")
        limit_msg = str(cm.exception)
        self.assertIn("Domain limit reached", limit_msg)
        self.assertNotEqual(limit_msg, auth_msg)
        self.assertNotIn(key2, limit_msg)
        # Never in stored rows or events either.
        dump = json.dumps([dict(r) for r in self.conn.execute(
            "SELECT * FROM sending_domains").fetchall()])
        dump += json.dumps([dict(r) for r in self.conn.execute(
            "SELECT * FROM events").fetchall()])
        self.assertNotIn(key, dump)
        self.assertNotIn(key2, dump)


class ProviderStatusTest(RepliesCase):
    def test_reply_status_partially_verified_with_verified_mx_is_on(self):
        self.fake.add_domain(
            "reply.acme.test", id="rp1", status="partially_verified",
            capabilities={"sending": "disabled", "receiving": "enabled"},
            records=[
                {"record": "Receiving", "type": "MX",
                 "name": "reply.acme.test", "value": "mx",
                 "status": "verified"},
                {"record": "DKIM", "type": "TXT", "name": "dkim",
                 "value": "p=k", "status": "pending"}])
        res = providers.resend_reply_connect({"api_key": "k"},
                                             "reply.acme.test")
        self.assertEqual(res["status"], "verified")
        # Pending receiving MX does not count as on.
        self.fake.domains["rp1"]["records"][0]["status"] = "pending"
        res2 = providers.resend_reply_connect({"api_key": "k"},
                                              "reply.acme.test")
        self.assertEqual(res2["status"], "pending")

    def test_sending_status_partial_ignores_receiving_mx_but_not_sending_record(self):
        records = [
            {"record": "Receiving", "type": "MX", "name": "acme.test",
             "value": "mx", "status": "pending"},
            {"record": "DKIM", "type": "TXT", "name": "resend._domainkey",
             "value": "p=k", "status": "verified"},
            {"record": "SPF", "type": "MX", "name": "send",
             "value": "fb", "status": "verified"}]
        self.fake.add_domain("acme.test", id="base1",
                             status="partially_verified",
                             capabilities={"sending": "enabled",
                                           "receiving": "enabled"},
                             records=records)
        res = providers.resend_refresh({"api_key": "k"}, "base1")
        self.assertEqual(res["status"], "verified")
        # One sending record not verified -> sending is not verified.
        self.fake.domains["base1"]["records"][1]["status"] = "pending"
        res2 = providers.resend_refresh({"api_key": "k"}, "base1")
        self.assertEqual(res2["status"], "pending")


class OutgoingMailTest(RepliesCase):
    def _ready_campaign(self, owner, email, name, domain="acme.test"):
        contact = self._contact(email)
        camp = self._campaign(owner, name=name, steps=[
            {"subject": "Hello", "body": "Body"}], from_email=f"hi@{domain}")
        mid = self._generate(camp, contact, email, step=1, approve=True)
        return camp, mid

    def test_worker_sets_reply_to_only_when_replies_verified(self):
        owner = "owner@example.com"
        did = self._add_domain(owner=owner, domain="acme.test",
                               reply_status="verified",
                               reply_domain="reply.acme.test")
        camp, mid = self._ready_campaign(owner, "pat@client.test", "C1")
        r = worker.run_once(self.conn, live=None, poll=False)
        self.assertEqual(r["sent"], 1)
        self.assertEqual(len(self.fake.send_calls), 1)
        payload = self.fake.send_calls[0]["payload"]
        self.assertEqual(payload.get("reply_to"),
                         msgid.reply_address(mid, "reply.acme.test"))
        # Now replies are only pending: no Reply-To.
        self.conn.execute("UPDATE sending_domains SET reply_status='pending' "
                          "WHERE id=?", (did,))
        dbmod.safe_commit(self.conn)
        camp2, _ = self._ready_campaign(owner, "pat2@client.test", "C2")
        r2 = worker.run_once(self.conn, live=None, poll=False)
        self.assertEqual(r2["sent"], 1)
        self.assertEqual(len(self.fake.send_calls), 2)
        self.assertNotIn("reply_to", self.fake.send_calls[1]["payload"])

    def test_manual_send_sets_reply_to_only_when_replies_verified(self):
        owner = "owner@example.com"
        models.set_actor(owner)
        did = self._add_domain(owner=owner, domain="acme.test",
                               reply_status="verified",
                               reply_domain="reply.acme.test")
        camp, mid = self._ready_campaign(owner, "pat@client.test", "M1")
        status, body = api.campaign_send(self.conn, {}, {}, camp)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["sent"], 1)
        payload = self.fake.send_calls[0]["payload"]
        self.assertEqual(payload.get("reply_to"),
                         msgid.reply_address(mid, "reply.acme.test"))
        self.conn.execute("UPDATE sending_domains SET reply_status='pending' "
                          "WHERE id=?", (did,))
        dbmod.safe_commit(self.conn)
        camp2, _ = self._ready_campaign(owner, "pat2@client.test", "M2")
        status, body = api.campaign_send(self.conn, {}, {}, camp2)
        self.assertEqual(status, 200, body)
        self.assertNotIn("reply_to", self.fake.send_calls[1]["payload"])

    def test_idempotency_key_same_with_and_without_reply_to(self):
        creds = {"api_key": "k"}
        providers.resend_send(creds, "hi@acme.test", "Acme", "pat@x.test",
                              "Hi", "Body", None, message_id=11)
        providers.resend_send(creds, "hi@acme.test", "Acme", "pat@x.test",
                              "Hi", "Body", None, message_id=11,
                              reply_to="r-11-abc@reply.acme.test")
        keys = [c["headers"].get("Idempotency-Key")
                for c in self.fake.send_calls]
        self.assertTrue(keys[0])
        self.assertEqual(keys[0], keys[1])


class WorkerOrderTest(RepliesCase):
    def test_reply_stops_due_followup_before_pass_and_other_campaign_untouched(self):
        owner = "owner@example.com"
        did = self._add_domain(owner=owner, domain="acme.test",
                               reply_domain="reply.acme.test")
        a = self._contact("a@client.test", first="Ada")
        b = self._contact("b@client.test", first="Bob")
        steps = [{"subject": "One", "body": "First"},
                 {"subject": "Two", "body": "Second"}]
        camp = self._campaign(owner, name="Main", steps=steps)
        with self._unscoped():
            models.generate_messages(self.conn, camp,
                                     contact_ids=[a, b], step_number=1)
        for m in self.conn.execute(
                "SELECT m.id, ct.email AS email FROM messages m "
                "JOIN contacts ct ON ct.id=m.contact_id "
                "WHERE m.campaign_id=? AND m.step_number=1", (camp,)).fetchall():
            with self._unscoped():
                models.approve_message(self.conn, m["id"], 1, m["email"])
        with self._unscoped():
            models.run_send_simulation(self.conn, camp)
        # Generate and approve both follow-ups (due).
        for cid, email in ((a, "a@client.test"), (b, "b@client.test")):
            self._generate(camp, cid, email, step=2, approve=True)
        # Another campaign for the same person, paused so the worker ignores it.
        camp2 = self._campaign(owner, name="Other", steps=steps, status="paused")
        m2_step1 = self._generate(camp2, a, "a@client.test", step=1, approve=True, send=True)
        m2_step2 = self._generate(camp2, a, "a@client.test", step=2, approve=True)
        # A replies to step 1 of Main seconds before the worker pass.
        a_step1 = self._message_id(camp, a, 1)
        self._reply_item(a_step1, "reply.acme.test", "r-a-1",
                         sender="a@client.test", text="Actually, yes")
        r = worker.run_once(self.conn, live=False, poll=True)
        self.assertEqual(r["sent"], 1)                # only Bob's follow-up
        self.assertEqual(models.get_message(self.conn, a_step1)["status"], "replied")
        self.assertEqual(models.get_message(
            self.conn, self._message_id(camp, a, 2))["status"], "skipped")
        self.assertEqual(models.get_message(
            self.conn, self._message_id(camp, b, 2))["status"], "sent")
        # Other campaign's step 2 is untouched (paused, still approved).
        self.assertEqual(models.get_message(self.conn, m2_step2)["status"], "approved")
        self.assertEqual(models.get_message(self.conn, m2_step1)["status"], "sent")

    def test_reply_to_step1_after_step2_went_out_stops_step3(self):
        owner = "owner@example.com"
        self._add_domain(owner=owner, domain="acme.test",
                         reply_domain="reply.acme.test")
        cid = self._contact("c@client.test")
        steps = [{"subject": "1", "body": "b1"}, {"subject": "2", "body": "b2"},
                 {"subject": "3", "body": "b3"}]
        camp = self._campaign(owner, name="Seq3", steps=steps)
        m1 = self._generate(camp, cid, "c@client.test", step=1,
                            approve=True, send=True)
        self._generate(camp, cid, "c@client.test", step=2, approve=True, send=True)
        m3 = self._generate(camp, cid, "c@client.test", step=3, approve=True)
        self._reply_item(m1, "reply.acme.test", "r-step1",
                         sender="c@client.test", text="reply to first")
        summary, failed = replies.check_all(self.conn)
        self.assertFalse(failed)
        self.assertEqual(summary["replies"], 1)
        st = {m["step_number"]: m["status"] for m in models.list_messages(
            self.conn, campaign_id=camp)}
        self.assertEqual(st[1], "replied")
        self.assertEqual(st[2], "sent")
        self.assertEqual(st[3], "skipped")


class ReplyParsingTest(RepliesCase):
    def test_colleague_answer_stops_followups(self):
        owner = "owner@example.com"
        self._add_domain(owner=owner, domain="acme.test",
                         reply_domain="reply.acme.test")
        cid = self._contact("pat@client.test")
        camp = self._campaign(owner, name="Colleague", steps=[
            {"subject": "1", "body": "b1"}, {"subject": "2", "body": "b2"}])
        m1 = self._generate(camp, cid, "pat@client.test", step=1,
                            approve=True, send=True)
        m2 = self._generate(camp, cid, "pat@client.test", step=2, approve=True)
        self._reply_item(m1, "reply.acme.test", "r-colleague",
                         sender="colleague@client.test", sender_name="Colleague",
                         text="Pat asked me to answer")
        summary, failed = replies.check_all(self.conn)
        self.assertEqual(summary["replies"], 1)
        self.assertEqual(models.get_message(self.conn, m1)["status"], "replied")
        self.assertEqual(models.get_message(self.conn, m2)["status"], "skipped")
        rows = self._replies(owner)
        self.assertEqual(rows[0]["from_email"], "colleague@client.test")
        self.assertEqual(rows[0]["message_id"], m1)

    def test_comma_display_name_reply_stored_stopped_and_copy_reply_to(self):
        owner = "owner@example.com"
        did = self._add_domain(owner=owner, domain="acme.test",
                               reply_domain="reply.acme.test",
                               forward_to="member@owner.test",
                               from_email="hello@acme.test")
        cid = self._contact("ann@client.com")
        camp = self._campaign(owner, name="CommaName", steps=[
            {"subject": "1", "body": "b1"}, {"subject": "2", "body": "b2"}])
        m1 = self._generate(camp, cid, "ann@client.com", step=1,
                            approve=True, send=True)
        m2 = self._generate(camp, cid, "ann@client.com", step=2, approve=True)
        self._reply_item(m1, "reply.acme.test", "comma-1",
                         from_value="Smith, Ann <ann@client.com>",
                         text="Yes, let's talk")
        res = self._check(did)
        self.assertIsNone(res["error"])
        self.assertEqual(res["replies"], 1)
        rows = self._replies(owner)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["from_email"], "ann@client.com")
        self.assertEqual(models.get_message(self.conn, m1)["status"], "replied")
        self.assertEqual(models.get_message(self.conn, m2)["status"], "skipped")
        out = replies.forward_pending(self.conn)
        self.assertEqual(out, {"forwarded": 1, "failed": 0})
        self.assertEqual(len(self.fake.send_calls), 1)
        payload = self.fake.send_calls[0]["payload"]
        self.assertEqual(payload["to"], ["member@owner.test"])
        self.assertEqual(payload.get("reply_to"), "ann@client.com")

    def test_junk_sender_without_reply_to_still_stored_stopped_and_copied(self):
        owner = "owner@example.com"
        did = self._add_domain(owner=owner, domain="acme.test",
                               reply_domain="reply.acme.test",
                               forward_to="member@owner.test",
                               from_email="hello@acme.test")
        cid = self._contact("pat@client.test")
        camp = self._campaign(owner, name="JunkSender", steps=[
            {"subject": "1", "body": "b1"}, {"subject": "2", "body": "b2"}])
        m1 = self._generate(camp, cid, "pat@client.test", step=1,
                            approve=True, send=True)
        m2 = self._generate(camp, cid, "pat@client.test", step=2, approve=True)
        self._reply_item(m1, "reply.acme.test", "junk-1",
                         from_value="junk", text="mystery reply")
        res = self._check(did)
        self.assertIsNone(res["error"])
        self.assertEqual(res["replies"], 1)
        rows = self._replies(owner)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["body"], "mystery reply")
        self.assertEqual(models.get_message(self.conn, m1)["status"], "replied")
        self.assertEqual(models.get_message(self.conn, m2)["status"], "skipped")
        out = replies.forward_pending(self.conn)
        self.assertEqual(out, {"forwarded": 1, "failed": 0})
        self.assertEqual(len(self.fake.send_calls), 1)
        payload = self.fake.send_calls[0]["payload"]
        self.assertEqual(payload["to"], ["member@owner.test"])
        self.assertFalse(payload.get("reply_to"))

    def test_auto_replies_stored_as_auto_without_stopping_forwarding_or_unread(self):
        owner = "owner@example.com"
        did = self._add_domain(owner=owner, domain="acme.test",
                               reply_domain="reply.acme.test",
                               forward_to="me@owner.test")
        cid = self._contact("pat@client.test")
        camp = self._campaign(owner, name="Auto", steps=[
            {"subject": "1", "body": "b1"}, {"subject": "2", "body": "b2"}])
        m1 = self._generate(camp, cid, "pat@client.test", step=1,
                            approve=True, send=True)
        m2 = self._generate(camp, cid, "pat@client.test", step=2, approve=True)
        self._reply_item(m1, "reply.acme.test", "auto-1",
                         sender="pat@client.test", text="Away",
                         headers={"Auto-Submitted": "auto-replied"})
        self._reply_item(m1, "reply.acme.test", "auto-2",
                         sender="pat@client.test", text="Away",
                         headers={"X-Autoreply": "yes"})
        self._reply_item(m1, "reply.acme.test", "auto-3",
                         sender="postmaster@client.test", text="Delivery notice")
        res = self._check(did)
        self.assertIsNone(res["error"])
        self.assertEqual(res["auto"], 3)
        self.assertEqual(res["replies"], 0)
        rows = self._replies(owner)
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(r["kind"] == "auto" for r in rows))
        self.assertTrue(all(r["forward_to"] is None for r in rows))
        self.assertEqual(models.get_message(self.conn, m1)["status"], "sent")
        self.assertEqual(models.get_message(self.conn, m2)["status"], "approved")
        # Not forwarded.
        out = replies.forward_pending(self.conn)
        self.assertEqual(out, {"forwarded": 0, "failed": 0})
        self.assertEqual(self.fake.send_calls, [])
        # Not counted as unread (API unread only counts kind='reply').
        models.set_actor(owner)
        status, body = api.replies_list(self.conn, {}, {})
        self.assertEqual(status, 200)
        self.assertEqual(body["unread"], 0)


class FailureTest(RepliesCase):
    def _fail_case(self, mode):
        if mode == "401":
            return lambda *a: (401, {"message": "bad key"})
        if mode == "429":
            return lambda *a: (429, {"message": "slow down"})
        if mode == "500":
            return lambda *a: (500, {"message": "boom"})
        def network(*a):
            raise providers.ProviderError("could not reach the email provider: offline")
        return network

    def test_list_failures_store_right_plain_error(self):
        cases = {
            "401": replies._REPLY_TEXTS["auth"],
            "429": replies._REPLY_TEXTS["rate"],
            "500": "Resend could not check for replies (HTTP 500). It will try again shortly.",
            "network": replies._REPLY_TEXTS["network"],
        }
        did = self._add_domain(owner="owner@example.com", domain="acme.test")
        for mode, expected in cases.items():
            with self.subTest(mode=mode):
                failure = self._fail_case(mode)
                self.fake.on_call = lambda method, path, qs, body, headers, k, f=failure: (
                    f() if method == "GET" and path == "/emails/receiving" else None)
                self.conn.execute("UPDATE sending_domains SET reply_error=NULL, "
                                  "reply_checked_at=NULL WHERE id=?", (did,))
                dbmod.safe_commit(self.conn)
                res = self._check(did)
                self.assertEqual(res["error"], expected)
                self.assertEqual(self._domain_row(did)["reply_error"], expected)
                self.assertNotIn("re_test_secret_123", expected)
        self.fake.on_call = None

    def test_worker_holds_followups_on_failure_then_clears(self):
        owner = "owner@example.com"
        did = self._add_domain(owner=owner, domain="acme.test",
                               reply_status="verified")
        cid = self._contact("pat@client.test")
        camp = self._campaign(owner, name="Hold", steps=[
            {"subject": "1", "body": "b1"}, {"subject": "2", "body": "b2"}])
        m1 = self._generate(camp, cid, "pat@client.test", step=1, approve=True)
        m2 = self._generate(camp, cid, "pat@client.test", step=2, approve=True)
        self.fake.on_call = lambda method, path, qs, body, headers, k: (
            (401, {"message": "bad"}) if method == "GET"
            and path == "/emails/receiving" else None)
        r = worker.run_once(self.conn, live=False, poll=True)
        self.assertEqual(r["sent"], 1)                  # first email still sent
        self.assertEqual(r["held"].get("replies_unchecked"), 1)
        self.assertEqual(models.get_message(self.conn, m1)["status"], "sent")
        self.assertEqual(models.get_message(self.conn, m2)["status"], "approved")
        self.assertEqual(self._domain_row(did)["reply_error"],
                         replies._REPLY_TEXTS["auth"])
        msgs = models.list_messages(self.conn, campaign_id=camp)
        models.add_send_issues(self.conn, msgs, owner)
        models.add_waiting(self.conn, msgs, models.get_campaign(self.conn, camp))
        held_msg = next(m for m in msgs if m["id"] == m2)
        self.assertEqual(held_msg["waiting"]["reason"], "replies_unchecked")
        self.assertIn("couldn’t check for replies", held_msg["waiting"]["text"])
        # Good check clears the error and waiting text.
        self.fake.on_call = None
        summary, failed = replies.check_all(self.conn)
        self.assertEqual(failed, set())
        self.assertIsNone(summary["error"])
        self.assertIsNone(self._domain_row(did)["reply_error"])
        self.assertTrue(self._domain_row(did)["reply_checked_at"])
        with self._unscoped():
            msgs2 = models.list_messages(self.conn, campaign_id=camp)
        models.add_send_issues(self.conn, msgs2, owner)
        models.add_waiting(self.conn, msgs2, models.get_campaign(self.conn, camp))
        self.assertNotEqual(
            next(m for m in msgs2 if m["id"] == m2)["waiting"]["reason"],
            "replies_unchecked")
        # Next pass sends the held follow-up.
        r2 = worker.run_once(self.conn, live=False, poll=True)
        self.assertEqual(r2["sent"], 1)
        self.assertEqual(models.get_message(self.conn, m2)["status"], "sent")

    def test_one_owners_failure_does_not_hold_another_and_no_source_sends(self):
        owner_a = "a@owner.test"
        owner_b = "b@owner.test"
        self._add_domain(owner=owner_a, domain="a.test")
        ca = self._contact("pa@client.test")
        cb = self._contact("pb@client.test")
        camp_a = self._campaign(owner_a, name="A", steps=[
            {"subject": "1", "body": "b1"}, {"subject": "2", "body": "b2"}])
        ma1 = self._generate(camp_a, ca, "pa@client.test", step=1, approve=True)
        ma2 = self._generate(camp_a, ca, "pa@client.test", step=2, approve=True)
        camp_b = self._campaign(owner_b, name="B", steps=[
            {"subject": "1", "body": "b1"}, {"subject": "2", "body": "b2"}])
        mb1 = self._generate(camp_b, cb, "pb@client.test", step=1, approve=True)
        mb2 = self._generate(camp_b, cb, "pb@client.test", step=2, approve=True)
        self.fake.on_call = lambda method, path, qs, body, headers, k: (
            (500, {"message": "down"}) if method == "GET"
            and path == "/emails/receiving" else None)
        r = worker.run_once(self.conn, live=False, poll=True)
        self.assertEqual(r["held"].get("replies_unchecked"), 1)
        self.assertEqual(models.get_message(self.conn, ma1)["status"], "sent")
        self.assertEqual(models.get_message(self.conn, ma2)["status"], "approved")
        self.assertEqual(models.get_message(self.conn, mb1)["status"], "sent")
        self.assertEqual(models.get_message(self.conn, mb2)["status"], "sent")

    def test_manual_send_holds_followups_on_failed_check(self):
        owner = "owner@example.com"
        models.set_actor(owner)
        self._add_domain(owner=owner, domain="acme.test",
                         reply_status="verified",
                         from_email="hi@acme.test")
        cid = self._contact("pat@client.test")
        camp = self._campaign(owner, name="ManualHold", steps=[
            {"subject": "1", "body": "b1"}, {"subject": "2", "body": "b2"}],
            from_email="hi@acme.test")
        m1 = self._generate(camp, cid, "pat@client.test", step=1, approve=True)
        m2 = self._generate(camp, cid, "pat@client.test", step=2, approve=True)
        self.fake.on_call = lambda method, path, qs, body, headers, k: (
            (500, {"message": "down"}) if method == "GET"
            and path == "/emails/receiving" else None)
        status, body = api.campaign_send(self.conn, {}, {}, camp)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["sent"], 1)
        self.assertEqual(body["held"].get("replies_unchecked"), 1)
        self.assertEqual(models.get_message(self.conn, m1)["status"], "sent")
        self.assertEqual(models.get_message(self.conn, m2)["status"], "approved")
        self.assertEqual(len(self.fake.send_calls), 1)
        self.assertEqual(self.fake.send_calls[0]["payload"]["to"],
                         ["pat@client.test"])


class IsolationTest(RepliesCase):
    def test_unsigned_mail_is_never_fetched_stored_or_logged(self):
        owner = "owner@example.com"
        did = self._add_domain(owner=owner, domain="acme.test",
                               reply_domain="reply.acme.test")
        cid = self._contact("pat@client.test")
        camp = self._campaign(owner, name="C")
        self._generate(camp, cid, "pat@client.test", step=1, approve=True, send=True)
        marker = "SECRET-UNSIGNED-BODY-42"
        self.fake.add_received({
            "id": "unsigned-1", "created_at": _now_iso(),
            "to": ["someone@reply.acme.test"],
            "from": {"name": "Noise", "email": "noise@else.test"},
            "subject": "Unsigned " + marker, "text": marker,
            "headers": {}})
        res = self._check(did)
        self.assertIsNone(res["error"])
        self.assertEqual(res["new"], 0)
        detail_gets = [c for c in self.fake.calls
                       if c["method"] == "GET" and
                       c["path"].startswith("/emails/receiving/")]
        self.assertEqual(detail_gets, [])
        self.assertEqual(self._replies(), [])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM inbound_events").fetchone()[0], 0)
        events = json.dumps([dict(r) for r in self.conn.execute(
            "SELECT * FROM events").fetchall()])
        self.assertNotIn(marker, events)
        self.assertNotIn("noise@else.test", events)

    def test_signed_address_of_another_workspace_ignored(self):
        self._add_domain(owner="a@owner.test", domain="a.test",
                         reply_domain="reply.a.test")
        cb = self._contact("pb@client.test")
        camp_b = self._campaign("b@owner.test", name="B")
        mid_b = self._generate(camp_b, cb, "pb@client.test", step=1,
                               approve=True, send=True)
        marker = "FOREIGN-BODY-XYZ"
        self.fake.add_received({
            "id": "foreign-1", "created_at": _now_iso(),
            "to": [msgid.reply_address(mid_b, "reply.a.test")],
            "from": {"name": "Pat", "email": "pb@client.test"},
            "subject": "Foreign " + marker, "text": marker, "headers": {}})
        row = self.conn.execute(
            "SELECT * FROM sending_domains WHERE domain='a.test'").fetchone()
        res = replies.check_domain(self.conn, dict(row), time.monotonic() + 10)
        self.assertIsNone(res["error"])
        self.assertEqual(res["new"], 0)
        self.assertEqual(self._replies(), [])
        self.assertEqual(models.get_message(self.conn, mid_b)["status"], "sent")
        detail_gets = [c for c in self.fake.calls
                       if c["method"] == "GET" and
                       c["path"].startswith("/emails/receiving/")]
        self.assertEqual(detail_gets, [])
        events = json.dumps([dict(r) for r in self.conn.execute(
            "SELECT * FROM events").fetchall()])
        self.assertNotIn(marker, events)

    def test_api_other_workspace_404_or_omitted(self):
        owner_a = "a@owner.test"
        owner_b = "b@owner.test"
        did_a = self._add_domain(owner=owner_a, domain="a.test",
                                 reply_domain="reply.a.test")
        rid_a = self._insert_reply(owner=owner_a, uid="a:reply:1",
                                   body="private to A")
        models.set_actor(owner_b)
        status, body = api.replies_list(self.conn, {}, {})
        self.assertEqual(status, 200)
        self.assertEqual(body["replies"], [])
        with self.assertRaises(api.ApiError) as cm:
            api.reply_get(self.conn, {}, {}, rid_a)
        self.assertEqual(cm.exception.status, 404)
        with self.assertRaises(api.ApiError) as cm:
            api.reply_read(self.conn, {}, {"read": True}, rid_a)
        self.assertEqual(cm.exception.status, 404)
        with self.assertRaises(api.ApiError) as cm:
            api.reply_delete(self.conn, {}, {}, rid_a)
        self.assertEqual(cm.exception.status, 404)
        with self.assertRaises(api.ApiError) as cm:
            api.domain_replies_enable(self.conn, {}, {}, did_a)
        self.assertEqual(cm.exception.status, 404)
        # A's reply is untouched and still visible to A.
        rows = self._replies(owner_a)
        self.assertEqual(len(rows), 1)
        self.assertIsNone(rows[0]["read_at"])
        models.set_actor(owner_a)
        status, body = api.replies_list(self.conn, {}, {})
        self.assertEqual([r["id"] for r in body["replies"]], [rid_a])
        status, doms = api.domains_list(self.conn, {}, {})
        self.assertEqual([d["id"] for d in doms["domains"]], [did_a])


class AtomicTest(RepliesCase):
    def test_stop_failure_rolls_back_registration_and_next_pass_processes(self):
        owner = "owner@example.com"
        did = self._add_domain(owner=owner, domain="acme.test",
                               reply_domain="reply.acme.test")
        cid = self._contact("pat@client.test")
        camp = self._campaign(owner, name="Atomic", steps=[
            {"subject": "1", "body": "b1"}, {"subject": "2", "body": "b2"}])
        m1 = self._generate(camp, cid, "pat@client.test", step=1,
                            approve=True, send=True)
        m2 = self._generate(camp, cid, "pat@client.test", step=2, approve=True)
        self._reply_item(m1, "reply.acme.test", "atomic-1", text="hello")
        orig = models._stop_followups_for_message
        calls = {"n": 0}

        def boom(conn, msg):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("stop failed")
            return orig(conn, msg)
        with mock.patch.object(models, "_stop_followups_for_message", side_effect=boom):
            res = self._check(did)
        self.assertTrue(res["error"])
        self.assertEqual(self._replies(), [])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM inbound_events WHERE uid='resend:atomic-1'"
        ).fetchone()[0], 0)
        self.assertEqual(models.get_message(self.conn, m1)["status"], "sent")
        self.assertEqual(models.get_message(self.conn, m2)["status"], "approved")
        # Next pass processes the same reply normally.
        res2 = self._check(did)
        self.assertIsNone(res2["error"])
        self.assertEqual(res2["replies"], 1)
        self.assertEqual(len(self._replies()), 1)
        self.assertEqual(models.get_message(self.conn, m1)["status"], "replied")
        self.assertEqual(models.get_message(self.conn, m2)["status"], "skipped")

    def test_same_reply_seen_twice_stored_once(self):
        owner = "owner@example.com"
        did = self._add_domain(owner=owner, domain="acme.test",
                               reply_domain="reply.acme.test")
        cid = self._contact("pat@client.test")
        camp = self._campaign(owner, name="Dup")
        m1 = self._generate(camp, cid, "pat@client.test", step=1,
                            approve=True, send=True)
        self._reply_item(m1, "reply.acme.test", "dup-1", text="once")
        r1 = self._check(did)
        r2 = self._check(did)
        self.assertEqual(r1["replies"], 1)
        self.assertEqual(r2["replies"], 0)
        self.assertEqual(len(self._replies()), 1)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM inbound_events WHERE uid='resend:dup-1'"
        ).fetchone()[0], 1)


class PagingLimitsTest(RepliesCase):
    def test_first_check_over_500_not_error_and_later_stops_at_floor(self):
        did = self._add_domain(owner="owner@example.com", domain="acme.test")
        recent = _now_iso()
        self.fake.received = [
            {"id": f"bulk-{i}", "created_at": recent,
             "to": [f"u{i}@reply.acme.test"], "from": "x@y.test",
             "subject": "s", "headers": {}}
            for i in range(501)]
        for i in range(501):
            self.fake.details[f"bulk-{i}"] = dict(self.fake.received[i])
        res = self._check(did)
        self.assertIsNone(res["error"])
        self.assertEqual(res["new"], 0)
        self.assertEqual(len(self.fake.list_calls), 5)
        self.assertTrue(self._domain_row(did)["reply_checked_at"])
        # Later check: mail older than the floor ends paging at the first page.
        self.fake.list_calls.clear()
        cid = self._contact("pat@client.test")
        camp = self._campaign("owner@example.com", name="Old")
        m1 = self._generate(camp, cid, "pat@client.test", step=1,
                            approve=True, send=True)
        old_ts = _ago(days=3)
        self.fake.received = [
            {"id": f"old-{i}", "created_at": old_ts,
             "to": [msgid.reply_address(m1, "reply.acme.test")],
             "from": {"name": "Pat", "email": "pat@client.test"},
             "subject": "old", "headers": {}}
            for i in range(150)]
        for e in self.fake.received:
            self.fake.details[e["id"]] = dict(e, text="old")
        self.fake.calls.clear()
        res2 = self._check(did)
        self.assertIsNone(res2["error"])
        self.assertEqual(res2["new"], 0)
        self.assertEqual(len(self.fake.list_calls), 1)
        self.assertEqual(self._replies(), [])
        self.assertEqual(models.get_message(self.conn, m1)["status"], "sent")

    def test_51st_new_reply_errors_and_next_pass_finishes(self):
        owner = "owner@example.com"
        did = self._add_domain(owner=owner, domain="acme.test",
                               reply_domain="reply.acme.test")
        cid = self._contact("pat@client.test")
        camp = self._campaign(owner, name="Many")
        m1 = self._generate(camp, cid, "pat@client.test", step=1,
                            approve=True, send=True)
        addr = msgid.reply_address(m1, "reply.acme.test")
        ts = _now_iso()
        items = []
        for i in range(51):
            detail = {"id": f"m-{i}", "created_at": ts, "to": [addr],
                      "from": {"name": "Pat", "email": "pat@client.test"},
                      "subject": "Re: s", "text": f"body {i}", "headers": {}}
            items.append(detail)
        for i, detail in enumerate(items):
            # Add oldest-to-newest via newest insert so final order is m-0..m-50.
            self.fake.add_received(detail, newest=False)
        r1 = self._check(did)
        self.assertEqual(r1["error"], replies._REPLY_TEXTS["too_many"])
        self.assertEqual(len(self._replies(owner)), 50)
        self.assertEqual(self._domain_row(did)["reply_error"],
                         replies._REPLY_TEXTS["too_many"])
        r2 = self._check(did)
        self.assertIsNone(r2["error"])
        self.assertEqual(r2["replies"], 1)
        self.assertEqual(len(self._replies(owner)), 51)
        self.assertIsNone(self._domain_row(did)["reply_error"])

    def test_source_still_polled_when_status_failed_after_good_check(self):
        owner = "owner@example.com"
        did = self._add_domain(owner=owner, domain="acme.test",
                               reply_domain="reply.acme.test",
                               reply_status="verified")
        r0 = self._check(did)                    # good check sets checked_at
        self.assertIsNone(r0["error"])
        self.assertTrue(self._domain_row(did)["reply_checked_at"])
        # Resend now reports the receiving domain failed verification.
        self.fake.add_domain("reply.acme.test", id="rd1",
                             status="failed",
                             capabilities={"sending": "disabled",
                                           "receiving": "enabled"},
                             records=[{"record": "Receiving", "type": "MX",
                                       "name": "reply.acme.test",
                                       "value": "mx", "status": "pending"}])
        self.conn.execute("UPDATE sending_domains SET reply_remote_id='rd1' "
                          "WHERE id=?", (did,))
        dbmod.safe_commit(self.conn)
        res = replies.refresh(self.conn, self._domain_row(did))
        self.assertEqual(res["status"], "failed")
        self.assertEqual(self._domain_row(did)["reply_status"], "failed")
        cid = self._contact("pat@client.test")
        camp = self._campaign(owner, name="StillPolled")
        m1 = self._generate(camp, cid, "pat@client.test", step=1,
                            approve=True, send=True)
        self._reply_item(m1, "reply.acme.test", "after-fail",
                         sender="pat@client.test", text="still read")
        summary, failed = replies.check_all(self.conn)
        self.assertEqual(summary["domains"], 1)
        self.assertEqual(summary["replies"], 1)
        self.assertFalse(failed)
        self.assertEqual(len(self._replies(owner)), 1)


class UnreadableTest(RepliesCase):
    def _setup(self):
        owner = "owner@example.com"
        did = self._add_domain(owner=owner, domain="acme.test",
                               reply_domain="reply.acme.test")
        cid = self._contact("pat@client.test")
        camp = self._campaign(owner, name="Unread", steps=[
            {"subject": "1", "body": "b1"}, {"subject": "2", "body": "b2"}])
        m1 = self._generate(camp, cid, "pat@client.test", step=1,
                            approve=True, send=True)
        m2 = self._generate(camp, cid, "pat@client.test", step=2, approve=True)
        return owner, did, m1, m2

    def test_unreadable_younger_than_hour_errors_and_retries(self):
        owner, did, m1, m2 = self._setup()
        self._reply_item(m1, "reply.acme.test", "bad-young",
                         sender="pat@client.test", text="hello")
        self.fake.get_failures["bad-young"] = (404, {"message": "missing"})
        res = self._check(did)
        self.assertEqual(res["replies"], 0)
        self.assertTrue(res["error"])
        self.assertEqual(self._replies(), [])
        self.assertEqual(models.get_message(self.conn, m1)["status"], "sent")
        self.assertEqual(models.get_message(self.conn, m2)["status"], "approved")
        # Retried once Resend can read it.
        del self.fake.get_failures["bad-young"]
        res2 = self._check(did)
        self.assertIsNone(res2["error"])
        self.assertEqual(res2["replies"], 1)
        row = self._replies(owner)[0]
        self.assertEqual(row["body"], "hello")
        self.assertEqual(models.get_message(self.conn, m1)["status"], "replied")
        self.assertEqual(models.get_message(self.conn, m2)["status"], "skipped")

    def test_unreadable_older_than_hour_stored_fallback_and_stops(self):
        owner, did, m1, m2 = self._setup()
        self._reply_item(m1, "reply.acme.test", "bad-old",
                         sender="pat@client.test", text="hello",
                         created_at=_ago(hours=2))
        self.fake.get_failures["bad-old"] = (404, {"message": "missing"})
        res = self._check(did)
        self.assertIsNone(res["error"])
        self.assertEqual(res["replies"], 1)
        rows = self._replies(owner)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["body"], replies.UNREADABLE_BODY)
        self.assertEqual(models.get_message(self.conn, m1)["status"], "replied")
        self.assertEqual(models.get_message(self.conn, m2)["status"], "skipped")


class CopyTest(RepliesCase):
    def _copy_setup(self, forward_to="member@owner.test", from_name="Pat",
                    from_email="pat@client.test", body="Yes"):
        owner = "owner@example.com"
        self._add_domain(owner=owner, domain="acme.test",
                         reply_on=True, reply_domain="reply.acme.test",
                         from_email="hello@acme.test", from_name="Acme")
        cid = self._contact("pat@client.test", first="Pat", last="Person")
        camp = self._campaign(owner, name="Copy Camp")
        mid = self._generate(camp, cid, "pat@client.test", step=1,
                             approve=True, send=True)
        rid = self._insert_reply(
            owner=owner, uid="copy:" + uuid.uuid4().hex, from_email=from_email,
            from_name=from_name, subject="Re: Hello", body=body,
            forward_to=forward_to, message_id=mid, campaign_id=camp,
            contact_id=cid)
        return owner, rid

    def test_copy_sent_once_from_domain_with_headers_and_link_rules(self):
        owner, rid = self._copy_setup()
        with mock.patch.object(config, "PUBLIC_URL", ""):
            res = replies.forward_pending(self.conn)
        self.assertEqual(res, {"forwarded": 1, "failed": 0})
        self.assertEqual(len(self.fake.send_calls), 1)
        sent = self.fake.send_calls[0]
        payload, headers = sent["payload"], sent["headers"]
        self.assertEqual(payload["to"], ["member@owner.test"])
        self.assertIn("hello@acme.test", payload["from"])
        self.assertIn("Pat via Outreach", payload["from"])
        self.assertEqual(payload["reply_to"], "pat@client.test")
        self.assertEqual(payload["headers"].get("Auto-Submitted"),
                         "auto-generated")
        self.assertEqual(headers.get("Idempotency-Key"), f"reply-copy-{rid}")
        self.assertIn("Pat <pat@client.test>", payload["text"])
        self.assertNotIn("Read and reply", payload["text"])
        self.assertNotIn("/#/replies", payload["text"])
        # Sent once: second pass does nothing.
        res2 = replies.forward_pending(self.conn)
        self.assertEqual(res2, {"forwarded": 0, "failed": 0})
        self.assertEqual(len(self.fake.send_calls), 1)
        row = self._replies(owner)[0]
        self.assertIsNotNone(row["forwarded_at"])
        self.assertEqual(row["forward_attempts"], 1)
        # With PUBLIC_URL set, the copy has the link.
        owner2 = "other@owner.test"
        self._add_domain(owner=owner2, domain="other.test",
                         reply_domain="reply.other.test",
                         from_email="hello@other.test", from_name="Other")
        rid2 = self._insert_reply(owner=owner2, uid="copy:link",
                                  forward_to="member@other.test",
                                  from_email="pat@client.test", from_name="Pat")
        with mock.patch.object(config, "PUBLIC_URL", "https://app.example/"):
            replies.forward_pending(self.conn)
        self.assertIn("https://app.example/#/replies",
                      self.fake.send_calls[1]["payload"]["text"])

    def test_copy_not_sent_with_empty_forward_to(self):
        self._copy_setup(forward_to="")
        res = replies.forward_pending(self.conn)
        self.assertEqual(res, {"forwarded": 0, "failed": 0})
        self.assertEqual(self.fake.send_calls, [])
        row = self.conn.execute("SELECT * FROM replies").fetchone()
        self.assertEqual(row["forward_attempts"], 0)

    def test_copy_retried_at_most_three_times(self):
        owner, rid = self._copy_setup()
        self.fake.on_send = lambda payload, headers: (500, {"message": "down"})
        for _ in range(4):
            replies.forward_pending(self.conn)
        self.assertEqual(len(self.fake.send_calls), 3)
        row = self._replies(owner)[0]
        self.assertEqual(row["forward_attempts"], 3)
        self.assertIsNone(row["forwarded_at"])
        self.assertEqual(row["forward_error"],
                         replies._REPLY_TEXTS["forward_generic"])

    def test_copy_cleans_newline_in_sender_name(self):
        owner, rid = self._copy_setup(from_name="Pat\r\nBcc: evil@example.com")
        replies.forward_pending(self.conn)
        self.assertEqual(len(self.fake.send_calls), 1)
        payload, headers = (self.fake.send_calls[0]["payload"],
                            self.fake.send_calls[0]["headers"])
        self.assertNotIn("\r", payload["from"])
        self.assertNotIn("\n", payload["from"])
        self.assertNotIn("Bcc", headers)
        self.assertIn("Pat Bcc: evil@example.com", payload["from"])


class SharedDomainTest(RepliesCase):
    def test_shared_domain_reply_stored_under_campaign_owner(self):
        owner = "campaign-owner@example.test"
        shared_id = self._add_domain(owner=None, domain="shared.test",
                                     reply_domain="reply.shared.test")
        cid = self._contact("pat@client.test")
        camp = self._campaign(owner, name="SharedCamp", steps=[
            {"subject": "1", "body": "b1"}, {"subject": "2", "body": "b2"}])
        m1 = self._generate(camp, cid, "pat@client.test", step=1,
                            approve=True, send=True)
        m2 = self._generate(camp, cid, "pat@client.test", step=2, approve=True)
        self._reply_item(m1, "reply.shared.test", "shared-1",
                         sender="pat@client.test", text="hello")
        res = self._check(shared_id)
        self.assertIsNone(res["error"])
        rows = self._replies(owner)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["owner_email"], owner)
        self.assertEqual(models.get_message(self.conn, m1)["status"], "replied")
        self.assertEqual(models.get_message(self.conn, m2)["status"], "skipped")

    def test_shared_domain_failure_holds_followups(self):
        owner = "campaign-owner@example.test"
        shared_id = self._add_domain(owner=None, domain="shared.test",
                                     reply_domain="reply.shared.test")
        cid = self._contact("pat@client.test")
        camp = self._campaign(owner, name="SharedFail", steps=[
            {"subject": "1", "body": "b1"}, {"subject": "2", "body": "b2"}])
        m1 = self._generate(camp, cid, "pat@client.test", step=1, approve=True)
        m2 = self._generate(camp, cid, "pat@client.test", step=2, approve=True)
        self.fake.on_call = lambda method, path, qs, body, headers, k: (
            (500, {"message": "down"}) if method == "GET"
            and path == "/emails/receiving" else None)
        r = worker.run_once(self.conn, live=False, poll=True)
        self.assertEqual(r["sent"], 1)
        self.assertEqual(r["held"].get("replies_unchecked"), 1)
        self.assertEqual(models.get_message(self.conn, m1)["status"], "sent")
        self.assertEqual(models.get_message(self.conn, m2)["status"], "approved")
        self.assertTrue(self._domain_row(shared_id)["reply_error"])


def _raw_email(headers, body="hello there"):
    h = "".join(f"{k}: {v}\r\n" for k, v in headers.items())
    return (h + "\r\n" + body).encode("utf-8")


class ImapTest(RepliesCase):
    def test_imap_reply_stored_and_stops_followups_atomically(self):
        owner = "owner@example.com"
        cid = self._contact("pat@client.test")
        camp = self._campaign(owner, name="Imap", steps=[
            {"subject": "1", "body": "b1"}, {"subject": "2", "body": "b2"}])
        m1 = self._generate(camp, cid, "pat@client.test", step=1,
                            approve=True, send=True)
        m2 = self._generate(camp, cid, "pat@client.test", step=2, approve=True)
        raw = _raw_email({
            "From": "Pat <pat@client.test>", "Reply-To": "pat@client.test",
            "Subject": "Re: 1", "Message-ID": "<imap-r1@test>",
            "In-Reply-To": msgid.make(m1),
            "Date": "Mon, 26 Dec 2026 10:00:00 +0000",
        }, "Here is my answer")
        # Stop failure rolls back both the ledger entry and stored reply.
        with mock.patch.object(models, "_stop_followups_for_message",
                               side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                inbox.process_raw(self.conn, raw, owner=owner)
        self.assertEqual(self._replies(), [])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM inbound_events WHERE uid='<imap-r1@test>'"
        ).fetchone()[0], 0)
        self.assertEqual(models.get_message(self.conn, m1)["status"], "sent")
        self.assertEqual(models.get_message(self.conn, m2)["status"], "approved")
        # Normal processing stores it and stops in the same transaction.
        r = inbox.process_raw(self.conn, raw, owner=owner)
        self.assertEqual(r["status"], "processed")
        self.assertEqual(r["kind"], "reply")
        self.assertEqual(r["message_id"], m1)
        rows = self._replies(owner)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["uid"], "<imap-r1@test>")
        self.assertEqual(rows[0]["body"].strip(), "Here is my answer")
        self.assertEqual(models.get_message(self.conn, m1)["status"], "replied")
        self.assertEqual(models.get_message(self.conn, m2)["status"], "skipped")

    def test_address_only_matching_does_not_cross_workspaces(self):
        owner_a = "a@owner.test"
        owner_b = "b@owner.test"
        cid = self._contact("shared@client.test")
        camp_a = self._campaign(owner_a, name="A", steps=[
            {"subject": "A1", "body": "b"}])
        camp_b = self._campaign(owner_b, name="B", steps=[
            {"subject": "B1", "body": "b"}])
        ma = self._generate(camp_a, cid, "shared@client.test", step=1,
                            approve=True, send=True)
        mb = self._generate(camp_b, cid, "shared@client.test", step=1,
                            approve=True, send=True)
        # Address-only reply from A's mailbox matches A's campaign, not B's.
        raw = _raw_email({"From": "shared@client.test", "Subject": "Re: A1",
                          "Message-ID": "<imap-a@test>"}, "yes")
        r = inbox.process_raw(self.conn, raw, owner=owner_a)
        self.assertEqual(r["status"], "processed")
        self.assertEqual(r["message_id"], ma)
        self.assertEqual(models.get_message(self.conn, ma)["status"], "replied")
        self.assertEqual(models.get_message(self.conn, mb)["status"], "sent")
        # A reply in A's mailbox for a person only B emailed never matches B.
        cid2 = self._contact("onlyb@client.test")
        camp_b2 = self._campaign(owner_b, name="B2", steps=[
            {"subject": "B2", "body": "b"}])
        mb2 = self._generate(camp_b2, cid2, "onlyb@client.test", step=1,
                             approve=True, send=True)
        raw2 = _raw_email({"From": "onlyb@client.test", "Subject": "Re: B2",
                           "Message-ID": "<imap-b-only@test>"}, "yes")
        r2 = inbox.process_raw(self.conn, raw2, owner=owner_a)
        self.assertEqual(r2["status"], "review")
        self.assertEqual(models.get_message(self.conn, mb2)["status"], "sent")

    def test_malformed_email_still_stops_followups(self):
        owner = "owner@example.com"
        cid = self._contact("malformed@client.test")
        camp = self._campaign(owner, name="Malformed", steps=[
            {"subject": "1", "body": "b1"}, {"subject": "2", "body": "b2"}])
        m1 = self._generate(camp, cid, "malformed@client.test", step=1,
                            approve=True, send=True)
        m2 = self._generate(camp, cid, "malformed@client.test", step=2,
                            approve=True)
        raw = (b"From: malformed@client.test\r\n"
               b"Subject: Re: \xff\xfe broken\r\n"
               b"Date: definitely not a date\r\n"
               b"Content-Type: text/plain; charset=no-such-charset\r\n"
               b"\r\n"
               b"answer with \xff bytes\r\n")
        r = inbox.process_raw(self.conn, raw, owner=owner)
        self.assertIn(r["status"], ("processed",))
        self.assertEqual(r["kind"], "reply")
        self.assertEqual(models.get_message(self.conn, m1)["status"], "replied")
        self.assertEqual(models.get_message(self.conn, m2)["status"], "skipped")
        self.assertEqual(len(self._replies(owner)), 1)


class ApiTest(RepliesCase):
    def test_list_paging_before_has_more_preview_and_source(self):
        owner = "owner@example.com"
        models.set_actor(owner)
        ids = []
        for i in range(4):
            ids.append(self._insert_reply(
                owner=owner, uid=f"resend:id-{i}", subject=f"S{i}",
                body=f"  Hello\n\n  world {i}  " + "x" * 200))
        self._insert_reply(owner=owner, uid="imap:abc", subject="Imap",
                           body="from imap")
        status, body = api.replies_list(self.conn, {"limit": "2"}, {})
        self.assertEqual(status, 200)
        self.assertEqual(len(body["replies"]), 2)
        self.assertTrue(body["has_more"])
        self.assertEqual(body["unread"], 5)
        first = body["replies"][0]
        self.assertEqual(first["source"], "imap")
        self.assertEqual(first["preview"], "from imap")
        second = body["replies"][1]
        self.assertEqual(second["preview"],
                         ("Hello world 3 " + "x" * 200)[:160])
        self.assertNotIn("\n", second["preview"])
        # before=id pages to older rows.
        status, body2 = api.replies_list(
            self.conn, {"limit": "2", "before": str(ids[2])}, {})
        self.assertEqual([r["id"] for r in body2["replies"]],
                         [ids[1], ids[0]])
        self.assertFalse(body2["has_more"])
        # Detail includes full body and reply_to.
        status, detail = api.reply_get(self.conn, {}, {}, ids[3])
        self.assertEqual(status, 200)
        self.assertEqual(detail["reply"]["source"], "resend")
        self.assertIn("world 3", detail["reply"]["body"])
        self.assertIn("reply_to", detail["reply"])
        with self.assertRaises(api.ApiError):
            api.replies_list(self.conn, {"limit": "0"}, {})

    def test_read_unread_read_all_delete_and_deleted_not_reimported(self):
        owner = "owner@example.com"
        did = self._add_domain(owner=owner, domain="acme.test",
                               reply_domain="reply.acme.test")
        cid = self._contact("pat@client.test")
        camp = self._campaign(owner, name="ApiCamp")
        m1 = self._generate(camp, cid, "pat@client.test", step=1,
                            approve=True, send=True)
        self._reply_item(m1, "reply.acme.test", "api-1",
                         sender="pat@client.test", text="hello api")
        summary, failed = replies.check_all(self.conn)
        self.assertFalse(failed)
        self.assertEqual(summary["replies"], 1)
        models.set_actor(owner)
        status, body = api.replies_list(self.conn, {}, {})
        rid = body["replies"][0]["id"]
        self.assertEqual(body["unread"], 1)
        # Invalid read body.
        with self.assertRaises(api.ApiError) as cm:
            api.reply_read(self.conn, {}, {}, rid)
        self.assertEqual(cm.exception.status, 400)
        status, body = api.reply_read(self.conn, {}, {"read": True}, rid)
        self.assertEqual((status, body["unread"]), (200, 0))
        status, got = api.reply_get(self.conn, {}, {}, rid)
        self.assertTrue(got["reply"]["read"])
        status, body = api.reply_read(self.conn, {}, {"read": False}, rid)
        self.assertEqual(body["unread"], 1)
        status, body = api.replies_read_all(self.conn, {}, {})
        self.assertEqual(body["unread"], 0)
        # Delete removes the reply but the inbound ledger prevents re-import.
        status, body = api.reply_delete(self.conn, {}, {}, rid)
        self.assertEqual(status, 200)
        self.assertEqual(self._replies(owner), [])
        res = self._check(did)
        self.assertIsNone(res["error"])
        self.assertEqual(res["replies"], 0)
        self.assertEqual(self._replies(owner), [])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM inbound_events WHERE uid='resend:api-1'"
        ).fetchone()[0], 1)

    def test_domains_payload_has_replies_and_no_raw_reply_columns(self):
        owner = "owner@example.com"
        key = "re_domains_payload_secret"
        did = self._add_domain(
            owner=owner, domain="acme.test", key=key,
            reply_domain="reply.acme.test", reply_status="verified",
            forward_to="me@owner.test",
            reply_records=[{"label": "MX", "type": "MX", "name": "x",
                            "value": "mx"}])
        models.set_actor(owner)
        status, body = api.domains_list(self.conn, {}, {})
        self.assertEqual(status, 200)
        dom = next(d for d in body["domains"] if d["id"] == did)
        self.assertIn("replies", dom)
        self.assertEqual(dom["replies"]["status"], "verified")
        self.assertEqual(dom["replies"]["domain"], "reply.acme.test")
        self.assertEqual(dom["replies"]["forward_to"], "me@owner.test")
        self.assertEqual(dom["replies"]["records"][0]["type"], "MX")
        self.assertFalse([k for k in dom if k.startswith("reply_")])
        self.assertNotIn("provider_secret_ref", dom)
        self.assertNotIn(key, json.dumps(body))

    def test_html_only_becomes_text_and_body_limit(self):
        owner = "owner@example.com"
        did = self._add_domain(owner=owner, domain="acme.test",
                               reply_domain="reply.acme.test")
        cid = self._contact("pat@client.test")
        camp = self._campaign(owner, name="Html")
        m1 = self._generate(camp, cid, "pat@client.test", step=1,
                            approve=True, send=True)
        self._reply_item(m1, "reply.acme.test", "html-1", text=None,
                         html="<html><body><p>Hello <b>world</b> &amp; all</p></body></html>")
        res = self._check(did)
        self.assertEqual(res["replies"], 1)
        row = self._replies(owner)[0]
        self.assertIn("Hello world", row["body"])
        self.assertNotIn("<p>", row["body"])
        self.assertNotIn("<b>", row["body"])
        huge = "A" * (replies.BODY_LIMIT + 500)
        self._reply_item(m1, "reply.acme.test", "long-1", text=huge)
        res2 = self._check(did)
        self.assertEqual(res2["replies"], 1)
        row2 = [r for r in self._replies(owner) if r["uid"] == "resend:long-1"][0]
        self.assertEqual(len(row2["body"]), replies.BODY_LIMIT)
        self.assertEqual(row2["body"], huge[:replies.BODY_LIMIT])

    def test_check_endpoint_result_success_and_failure(self):
        owner = "owner@example.com"
        did = self._add_domain(owner=owner, domain="acme.test",
                               reply_domain="reply.acme.test", forward_to="")
        cid = self._contact("pat@client.test")
        camp = self._campaign(owner, name="Check")
        m1 = self._generate(camp, cid, "pat@client.test", step=1,
                            approve=True, send=True)
        self._reply_item(m1, "reply.acme.test", "check-1",
                         sender="pat@client.test", text="hello")
        models.set_actor(owner)
        status, body = api.replies_check(self.conn, {}, {})
        self.assertEqual(status, 200)
        self.assertEqual(body["ok"], True)
        self.assertEqual(body["new"], 1)
        self.assertIsNone(body["error"])
        self.assertEqual(len(self._replies(owner)), 1)
        # A failed check reports ok false with the plain error.
        self.fake.on_call = lambda method, path, qs, body, headers, k: (
            (429, {"message": "slow"}) if method == "GET"
            and path == "/emails/receiving" else None)
        status, body2 = api.replies_check(self.conn, {}, {})
        self.assertEqual(status, 200)
        self.assertEqual(body2["ok"], False)
        self.assertEqual(body2["new"], 0)
        self.assertEqual(body2["error"], replies._REPLY_TEXTS["rate"])


class MigrationAndDisconnectTest(RepliesCase):
    def test_migration_25_from_v24_adds_columns_table_and_keeps_rows(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.executescript(
            "CREATE TABLE sending_domains ("
            " id INTEGER PRIMARY KEY, domain TEXT, role TEXT, notes TEXT,"
            " owner_email TEXT, created_at TEXT);"
            "CREATE TABLE mailboxes ("
            " id INTEGER PRIMARY KEY, owner_email TEXT, status TEXT);"
            "INSERT INTO sending_domains (id, domain, role, owner_email) "
            "VALUES (1, 'old.example', 'sending', 'old@owner.test');"
            "INSERT INTO mailboxes (id, owner_email, status) "
            "VALUES (1, 'old@owner.test', 'active');"
            "PRAGMA user_version = 24;")
        conn.commit()
        applied = migrations.migrate(conn)
        self.assertEqual(applied, ["replies"])
        cols = {r[1] for r in conn.execute(
            "PRAGMA table_info(sending_domains)")}
        for col in ("reply_domain", "reply_remote_id", "reply_status",
                    "reply_records", "reply_forward_to", "reply_checked_at",
                    "reply_error"):
            self.assertIn(col, cols)
        mcols = {r[1] for r in conn.execute("PRAGMA table_info(mailboxes)")}
        self.assertTrue({"check_error", "checked_at"} <= mcols)
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' "
            "AND name='replies'").fetchone()[0], 1)
        self.assertEqual(conn.execute(
            "SELECT domain FROM sending_domains WHERE id=1").fetchone()[0],
            "old.example")
        self.assertEqual(conn.execute(
            "SELECT owner_email FROM mailboxes WHERE id=1").fetchone()[0],
            "old@owner.test")
        # Running again is safe and applies nothing.
        self.assertEqual(migrations.migrate(conn), [])
        self.assertEqual(migrations.current_version(conn), 25)

    def test_disconnect_provider_clears_reply_settings(self):
        owner = "owner@example.com"
        did = self._add_domain(
            owner=owner, domain="acme.test", key="re_disc_secret",
            reply_domain="reply.acme.test", reply_status="verified",
            reply_records=[{"type": "MX"}], forward_to="me@owner.test",
            reply_checked_at=_now_iso(), reply_error="old error",
            reply_remote_id="rp9")
        ref = self._domain_row(did)["provider_secret_ref"]
        self.assertIsNotNone(secrets.get(self.conn, ref))
        models.set_actor(owner)
        status, body = api.domain_provider_disconnect(self.conn, {}, {}, did)
        self.assertEqual(status, 200)
        row = self._domain_row(did)
        for col in ("provider", "provider_secret_ref", "provider_remote_id",
                    "provider_status", "provider_records", "provider_region",
                    "reply_domain", "reply_remote_id", "reply_status",
                    "reply_records", "reply_forward_to", "reply_checked_at",
                    "reply_error"):
            self.assertIsNone(row[col], col)
        self.assertIsNone(secrets.get(self.conn, ref))


class RepliesHttpTest(test_server.ServerTestBase):
    def setUp(self):
        super().setUp()
        self.fake = FakeResend()
        self._orig_http = providers._http
        providers._http = self.fake._http
        self.addCleanup(lambda: setattr(providers, "_http", self._orig_http))

    def _domain(self, domain, api_key, from_email):
        status, body, _, _ = self.post("/api/domains",
                                       {"domain": domain, "role": "sending"})
        self.assertEqual(status, 200, body)
        status, body, _, _ = self.get("/api/domains")
        did = [d for d in body["domains"] if d["domain"] == domain][0]["id"]
        status, body, _, _ = self.post(
            f"/api/domains/{did}/provider/connect",
            {"provider": "resend", "api_key": api_key,
             "from_email": from_email, "from_name": "Acme"})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["status"], "verified")
        return did

    def test_default_forward_to_is_login_email_even_in_shared_workspace(self):
        owner = "member@example.com"
        did1 = self._domain("acme.example.com", "re_http_secret_1",
                            "hi@acme.example.com")
        status, body, _, _ = self.post(
            f"/api/domains/{did1}/replies/enable", {})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["replies"]["forward_to"], owner)
        self.assertEqual(body["replies"]["domain"], "reply.acme.example.com")
        # Create a second member and add them to the owner's workspace.
        status, _, _, _ = self.post("/api/members", {
            "email": "second@example.com", "password": "another-pass-123",
            "display_name": "Second"})
        self.assertEqual(status, 200)
        status, _, _, _ = self.post("/api/workspace/members",
                                    {"email": "second@example.com"})
        self.assertEqual(status, 200)
        did2 = self._domain("other.example.com", "re_http_secret_2",
                            "hi@other.example.com")
        status, _, headers, _ = self.post("/api/auth/login", {
            "email": "second@example.com", "password": "another-pass-123"})
        self.assertEqual(status, 200)
        self.cookie = self._cookie_from(headers)
        status, _, _, _ = self.post("/api/workspace/switch",
                                    {"workspace": owner})
        self.assertEqual(status, 200)
        status, body, _, _ = self.post(
            f"/api/domains/{did2}/replies/enable", {})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["replies"]["forward_to"], "second@example.com")
        # /api/domains exposes nested replies and never raw reply_* columns or keys.
        status, doms, _, _ = self.get("/api/domains")
        self.assertEqual(status, 200)
        dom = next(d for d in doms["domains"] if d["id"] == did2)
        self.assertEqual(dom["replies"]["forward_to"], "second@example.com")
        self.assertFalse([k for k in dom if k.startswith("reply_")])
        dump = json.dumps(body) + json.dumps(doms)
        self.assertNotIn("re_http_secret_1", dump)
        self.assertNotIn("re_http_secret_2", dump)
        # Key never appears in errors or events either.
        self.fake.on_call = lambda method, path, qs, body, headers, k: (
            (403, {"message": f"limit reached for {k}"})
            if method == "POST" and path == "/domains"
            and str((body or {}).get("name") or "").startswith("reply.")
            else None)
        did3 = self._domain("third.example.com", "re_http_secret_3",
                            "hi@third.example.com")
        status, err, _, _ = self.post(
            f"/api/domains/{did3}/replies/enable", {})
        self.assertEqual(status, 400, err)
        self.assertIn("limit reached", err["error"])
        self.assertNotIn("re_http_secret_3", json.dumps(err))
        status, events, _, _ = self.get("/api/events")
        self.assertEqual(status, 200)
        edump = json.dumps(events)
        self.assertNotIn("re_http_secret_1", edump)
        self.assertNotIn("re_http_secret_2", edump)
        self.assertNotIn("re_http_secret_3", edump)


if __name__ == "__main__":
    unittest.main()
