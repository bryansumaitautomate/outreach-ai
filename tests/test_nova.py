"""Nova's safeguards: chat turns that can be retried without acting twice, and
approvals that only the member can give. Models and mail are always fakes."""
import base64
import json
import sqlite3
import threading
import time
import unittest
import urllib.error
from unittest.mock import patch

from outreach import assistant, drafter, models, nova

try:
    from tests.test_server import ServerTestBase
except ImportError:
    from test_server import ServerTestBase

ME = "member@example.com"
PATH = "/api/assistant/threads"


class NovaTestBase(ServerTestBase):
    def setUp(self):
        super().setUp()
        self.sent = []
        self.model = {"reply": "ok"}
        self.fail_send = False

        def send(to, subject, body, *a, **k):
            if self.fail_send:
                raise RuntimeError("refused")
            self.sent.append((to, subject))
        for target, value in (
                ("outreach.drafter.is_enabled", lambda conn=None: True),
                ("outreach.drafter.complete_json", self._answer),
                ("outreach.api._resolve_live_send_fn", lambda *a: (send, "fake"))):
            p = patch(target, value)
            p.start()
            self.addCleanup(p.stop)

    def _answer(self, conn, system, prompt, client=None, *, images=None):
        self.prompt = prompt
        self.images = images
        if isinstance(self.model, Exception):
            raise self.model
        return self.model(prompt) if callable(self.model) else self.model

    def say(self, text, *actions, chat=None, reply="ok", **extra):
        if actions:
            self.model = {"reply": reply, "actions": list(actions)}
        body = dict({"workspace": ME, "text": text}, **extra)
        if chat:
            body.setdefault("revision", chat["revision"])
        return self.post(f"{PATH}/{chat['id']}" if chat else PATH, body)[:2]

    def ok(self, *a, **k):
        status, chat = self.say(*a, **k)
        self.assertEqual(status, 200, chat)
        return chat

    def decide(self, chat, decision, pid=None, **extra):
        pid = pid or max(int(i) for i in chat["proposals"])
        return self.post(f"{PATH}/{chat['id']}", dict({
            "workspace": ME, "revision": chat["revision"], "proposal": pid,
            "decision": decision}, **extra))[:2]

    def db(self, sql, *args):
        """Change stored state directly, on whichever backend is in use."""
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(sql, args)
            conn.commit()
        finally:
            conn.close()

    def lists(self):
        return [l["name"] for l in self.get("/api/lists")[1]["lists"]]

    def other_member(self):
        _, _, headers, _ = self.post("/api/auth/register", {
            "email": "other@example.com", "password": "test-password-123"})
        return self._cookie_from(headers)


class NovaTurnTest(NovaTestBase):
    def together(self, *calls):
        out = [None] * len(calls)

        def go(i):
            out[i] = calls[i]()
        ts = [threading.Thread(target=go, args=(i,)) for i in range(len(calls))]
        [t.start() for t in ts]
        [t.join(20) for t in ts]
        return out

    def slowly(self, *actions):
        def answer(prompt):
            time.sleep(0.4)
            return {"actions": list(actions)}
        self.model = answer

    def test_two_tabs_at_the_same_version_act_once(self):
        chat = self.ok("hello")
        self.slowly({"type": "create_list", "name": "Once"})
        got = self.together(*[lambda: self.say("create a list Once", chat=chat)] * 2)
        self.assertEqual(sorted(s for s, _ in got), [200, 409])
        self.assertEqual(self.lists(), ["Once"])
        refused = next(b for s, b in got if s == 409)
        self.assertIn(refused["code"], ("busy", "conflict"))

    def test_overlapping_requests_do_not_disturb_each_other(self):
        """One shared SQLite connection gave false sign-outs and 500s."""
        def hammer(call):
            return lambda: [call(i)[0] for i in range(40)]
        got = self.together(*[hammer(c) for c in (
            lambda i: self.get("/api/campaigns"), lambda i: self.get("/api/senders"),
            lambda i: self.get("/api/ai/key"), lambda i: self.get("/api/contacts"),
            lambda i: self.post("/api/lists", {"name": f"L{i}"}))])
        self.assertEqual({s for statuses in got for s in statuses} - {200, 201}, set())
        self.assertEqual(len(self.lists()), 40)

    def test_duplicate_first_request_makes_one_chat(self):
        self.slowly({"type": "create_list", "name": "Once"})
        got = self.together(*[lambda: self.say("create a list Once", request_id="first-request")] * 2)
        self.assertEqual(sorted(s for s, _ in got), [200, 409])
        self.assertEqual(next(b for s, b in got if s == 409)["code"], "in_progress")
        self.assertEqual(self.lists(), ["Once"])
        self.assertEqual(len(self.get(PATH)[1]["threads"]), 1)

    def test_retry_after_a_lost_response_returns_the_first_outcome(self):
        first = self.ok("create a list A", {"type": "create_list", "name": "A"},
                        request_id="lost-response")
        state = self.get("/api/assistant/requests/lost-response")[1]
        self.assertEqual((state["status"], state["thread_id"], state["finished"]),
                         ("done", first["id"], 1))
        self.assertEqual(self.ok("create a list A", request_id="lost-response"), first)
        self.assertEqual(self.lists(), ["A"])
        self.assertEqual(self.get("/api/assistant/requests/never-seen")[1]["status"], "unknown")
        self.cookie = self.other_member()
        self.assertEqual(self.get("/api/assistant/requests/lost-response")[1]["status"], "unknown")

    def test_chat_cannot_be_deleted_under_a_running_turn(self):
        chat = self.ok("hello")
        self.slowly({"type": "create_list", "name": "A"})
        url = f"{PATH}/{chat['id']}"

        def during():
            seen, limit = self.get(url)[1], time.time() + 5
            while not seen.get("pending") and time.time() < limit:
                time.sleep(0.01)
                seen = self.get(url)[1]
            return seen["pending"]["text"], self.request("DELETE", url)[0]
        (status, _), (text, deleted) = self.together(
            lambda: self.say("create a list A", chat=chat), during)
        self.assertEqual((status, text, deleted), (200, "create a list A", 409))
        self.assertEqual(self.request("DELETE", url)[0], 200)

    def test_stale_memory_and_model_commands_change_nothing(self):
        chat = self.ok("hello")
        self.ok("again", chat=chat)
        status, body = self.say("Remember that I like tea", chat=chat)
        self.assertEqual((status, body["code"]), (409, "conflict"))
        self.assertEqual(self.get("/api/assistant/memory")[1]["notes"], [])
        with patch("outreach.api._profile_command") as switch:
            self.assertEqual(self.say("switch to openai", chat=chat)[0], 409)
        switch.assert_not_called()

    def test_provider_failure_leaves_nothing_behind_and_can_be_retried(self):
        self.model = drafter.DraftError("secret detail sk-123")
        status, body = self.say("create a list A", request_id="will-retry")
        self.assertEqual((status, body["code"]), (502, "provider"))
        self.assertIn("Nothing was changed", body["error"])
        self.assertNotIn("sk-123", body["error"])
        self.assertEqual(self.get(PATH)[1]["threads"], [])
        chat = self.ok("create a list A", {"type": "create_list", "name": "A"},
                       request_id="will-retry")
        self.model = drafter.DraftError("down")
        self.assertEqual(self.say("more", chat=chat)[0], 502)
        self.model = {"reply": "fine"}
        self.assertEqual(len(self.ok("more", chat=chat)["messages"]), 4)   # not a conflict

    def test_malformed_model_replies_are_handled(self):
        for bad in ([], "text", 5, {"actions": 5}, {"actions": "create"},
                    {"actions": {"type": "create_list"}}, {"reply": {"a": 1}}):
            with self.subTest(bad=bad):
                self.model = bad
                status, body = self.say("create a list A")
                self.assertEqual((status, body["code"]), (502, "provider"))
        self.model = {"reply": "ok", "steps": 7, "intent": None, "actions": [
            5, None, {"type": {}}, {"type": "add_to_list", "list_name": "x", "contact_ids": 5},
            {"type": "delete_list", "list_id": True}]}
        self.ok("do things")
        self.assertEqual(self.lists(), [])

    def test_unbacked_claims_are_corrected(self):
        self.model = {"reply": "I've created the list A for you."}
        out = self.ok("hi")["messages"][-1]["content"]
        self.assertIn("Nothing was changed by this message", out)
        self.model = {"reply": "You have 3 campaigns."}
        self.assertNotIn("Nothing was", self.ok("hi")["messages"][-1]["content"])

    def _cut_off(self, outcomes, text="create lists"):
        """A chat whose host died part way through a turn."""
        chat = self.ok("hello")
        old = int(time.time()) - nova.LEASE - 5
        self.db("INSERT INTO nova_turns(user_id,workspace,request_id,thread_id,status,text,"
                "outcomes,beat) VALUES(1,?,'cut-off-turn',?,'running',?,?,?)",
                ME, chat["id"], text, json.dumps(outcomes), old)
        self.db("UPDATE nova_threads SET turn_id=(SELECT id FROM nova_turns WHERE "
                "request_id='cut-off-turn') WHERE id=?", chat["id"])
        return chat

    def test_interrupted_turn_reports_how_far_it_got(self):
        chat = self._cut_off([
            {"type": "create_list", "status": "done", "text": "Created the list “A”."},
            {"type": "create_list", "status": "running", "text": "Creating the list “B”…"}])
        after = self.get(f"{PATH}/{chat['id']}")[1]
        self.assertNotIn("pending", after)
        self.assertGreater(after["revision"], chat["revision"])
        last = after["messages"][-1]
        self.assertEqual([r["status"] for r in last["results"]], ["done", "unknown"])
        self.assertIn("cut off", last["content"])
        self.assertEqual(after["messages"][-2]["content"], "create lists")
        # The retry gets that account. It does not run the steps again.
        self.assertEqual(self.ok("create lists", chat=chat, request_id="cut-off-turn"), after)

    def test_interrupted_before_acting_runs_again(self):
        chat = self._cut_off([])
        out = self.ok("create a list A", {"type": "create_list", "name": "A"}, chat=chat,
                      request_id="cut-off-turn")
        self.assertEqual((self.lists(), len(out["messages"])), (["A"], 4))

    def test_a_turn_that_lost_its_claim_stops_acting(self):
        def answer(prompt):
            self.db("UPDATE nova_turns SET status='failed'")
            return {"actions": [{"type": "create_list", "name": "Late"}]}
        self.model = answer
        self.assertEqual(self.say("create a list Late")[0], 409)
        self.assertEqual(self.lists(), [])

    def test_failed_step_stops_the_steps_that_need_it(self):
        cid = self.post("/api/campaigns", {"name": "C"})[1]["id"]
        self.post("/api/contacts", {"first_name": "Al", "email": "al@x.io"})
        old = self.post("/api/lists", {"name": "New"})[1]["id"]
        self.assertTrue(old)
        with patch("outreach.models.create_contact_list", side_effect=RuntimeError("db down")):
            msg = self.ok("create a list New with everyone and draft for that list",
                          {"type": "create_list", "name": "New"},
                          {"type": "add_to_list", "list_name": "New", "all": True},
                          {"type": "generate_drafts", "campaign_id": cid, "list_name": "New"}
                          )["messages"][-1]
        self.assertEqual([r["status"] for r in msg["results"]], ["failed", "skipped", "skipped"])
        self.assertNotIn("db down", json.dumps(msg))
        self.assertEqual(self.get(f"/api/messages?campaign_id={cid}")[1]["messages"], [])

    def test_new_list_is_bound_to_what_was_created(self):
        self.post("/api/contacts", {"first_name": "Al", "email": "al@x.io"})
        old = self.post("/api/lists", {"name": "Leads"})[1]["id"]
        self.ok("create a list Leads and add everyone", {"type": "create_list", "name": "Leads"},
                {"type": "add_to_list", "list_name": "Leads", "all": True})
        counts = {l["id"]: l["member_count"] for l in self.get("/api/lists")[1]["lists"]}
        self.assertEqual((counts.pop(old), list(counts.values())), (0, [1]))
        out = self.ok("add everyone to Leads", {"type": "add_to_list", "list_name": "Leads",
                                                "all": True})["messages"][-1]["content"]
        self.assertIn("There are 2 lists called", out)


class NovaWholeRequestTest(NovaTestBase):
    """One message, everything done: Nova fills in the details itself."""

    ASK = ("reate athoehr camapgin called developer for pooling, then add "
           "lee.business.official@gmail.com to it as well reate 2 sequence 1 delay then draft")
    LEE = "lee.business.official@gmail.com"
    NAME = "developer for pooling"

    def setUp(self):
        super().setUp()
        for n in ("ann", "ben"):
            self.post("/api/contacts", {"first_name": n, "email": n + "@x.io"})
        self.steps = [
            {"type": "create_campaign", "name": self.NAME},
            {"type": "create_first_step", "campaign_name": self.NAME, "subject": "Hi", "body": "One"},
            {"type": "add_followup", "campaign_name": self.NAME, "step_number": 2, "wait_days": 1,
             "subject": "Re", "body": "Two"}]

    def check(self, chat):
        camps = [c for c in self.get("/api/campaigns")[1]["campaigns"] if c["name"] == self.NAME]
        self.assertEqual(len(camps), 1, chat["messages"][-1])
        camp = self.get(f"/api/campaigns/{camps[0]['id']}")[1]
        self.assertEqual([(s["subject"], s["wait_days"]) for s in camp["steps"]], [("Hi", 0), ("Re", 1)])
        mail = self.get(f"/api/messages?campaign_id={camp['id']}")[1]["messages"]
        self.assertEqual([(m["email"], m["first_name"], m["status"]) for m in mail],
                         [(self.LEE, "Lee", "pending_approval")])
        self.assertNotIn("couldn't", chat["messages"][-1]["content"])
        self.assertEqual(self.sent, [])

    def test_the_whole_request_is_done_in_one_go(self):
        self.check(self.ok(self.ASK, *self.steps, {
            "type": "generate_drafts", "campaign_name": self.NAME, "emails": [self.LEE]}))

    def test_added_before_the_steps_exist(self):
        self.check(self.ok(self.ASK, self.steps[0],
                           {"type": "add_to_campaign", "campaign_name": self.NAME, "emails": [self.LEE]},
                           *self.steps[1:], {"type": "generate_drafts", "campaign_name": self.NAME}))

    def test_typed_address_is_used_when_the_plan_says_everyone(self):
        self.check(self.ok(self.ASK, *self.steps, {
            "type": "generate_drafts", "campaign_name": self.NAME}))

    def test_guessed_campaign_id_and_text_numbers(self):
        for s in self.steps[1:]:
            s["campaign_id"] = 777
            s.pop("campaign_name")
        self.steps[2]["wait_days"] = "1"
        self.steps[2].pop("step_number")
        self.check(self.ok(self.ASK, *self.steps, {
            "type": "generate_drafts", "campaign_id": 777, "emails": [self.LEE]}))

    def test_an_unusable_step_is_corrected_without_the_user(self):
        good = [*self.steps, {"type": "generate_drafts", "campaign_name": self.NAME, "emails": [self.LEE]}]
        plans = [[self.steps[0], {"type": "add_sequence", "count": 2}, good[-1]], good]
        self.model = lambda prompt: {"reply": "ok", "actions": plans.pop(0)}
        self.check(self.ok(self.ASK))
        self.assertEqual(plans, [])

    def test_a_correction_can_ask_one_question_and_changes_nothing(self):
        plans = [{"reply": "ok", "actions": [self.steps[0], {"type": "mystery"}]},
                 {"clarify": "Which people should I add?", "actions": []}]
        self.model = lambda prompt: plans.pop(0)
        chat = self.ok("make a campaign and do the thing")
        self.assertEqual(chat["messages"][-1]["content"], "Which people should I add?")
        self.assertEqual(self.get("/api/campaigns")[1]["campaigns"], [])

    def test_a_correction_never_adds_a_send(self):
        plans = [[self.steps[0], {"type": "mystery"}],
                 [self.steps[0], {"type": "approve_and_send", "campaign_name": self.NAME}]]
        self.model = lambda prompt: {"reply": "ok", "actions": plans.pop(0)}
        chat = self.ok("make a campaign")
        self.assertFalse(chat.get("proposals"))
        self.assertIn("mystery", chat["messages"][-1]["content"])

    def test_an_address_nobody_typed_is_refused(self):
        self.ok("make a campaign and draft for the new lead", *self.steps, {
            "type": "generate_drafts", "campaign_name": self.NAME, "emails": ["made@up.io"]})
        self.assertNotIn("made@up.io", str(self.get("/api/contacts")[1]))
        self.assertEqual(self.get("/api/messages")[1]["messages"], [])

    def test_adding_a_known_contact_keeps_their_details(self):
        ct = self.post("/api/contacts", {"first_name": "Lee", "title": "CEO", "email": self.LEE})[1]["id"]
        self.check(self.ok(self.ASK, *self.steps[:1],
                           {"type": "create_contact", "first_name": "L", "email": self.LEE},
                           *self.steps[1:], {"type": "generate_drafts", "campaign_name": self.NAME,
                                             "emails": [self.LEE]}))
        self.assertEqual(self.get(f"/api/contacts/{ct}")[1]["title"], "CEO")

    def test_naming_someone_again_brings_them_back(self):
        draft = {"type": "generate_drafts", "campaign_name": self.NAME, "emails": [self.LEE]}
        self.check(self.ok(self.ASK, *self.steps, draft))
        cid = self.get("/api/campaigns")[1]["campaigns"][0]["id"]
        lee = self.get("/api/messages")[1]["messages"][0]["contact_id"]
        self.request("DELETE", f"/api/campaigns/{cid}/people/{lee}")
        chat = self.ok(f"add {self.LEE} back to {self.NAME}", dict(draft, type="add_to_campaign"))
        self.check(chat)


class NovaLoopholeTest(NovaTestBase):
    """Ways a plan could reach the wrong people."""

    def setUp(self):
        super().setUp()
        self.ids = [self.post("/api/contacts", {"first_name": f, "last_name": l, "email": e})[1]["id"]
                    for f, l, e in (("Ann", "Lim", "ann@x.io"), ("Ann", "Cruz", "cruz@x.io"),
                                    ("Ben", "Tan", "ben@x.io"))]
        self.cid = self.post("/api/campaigns", {"name": "Camp", "steps": [
            {"subject": "Hi", "body": "Hello", "wait_days": 0}]})[1]["id"]

    def mailed(self):
        return {m["email"] for m in self.get("/api/messages")[1]["messages"]}

    def add(self, text, **who):
        return self.ok(text, dict({"type": "add_to_campaign", "campaign_id": self.cid}, **who))

    def test_two_people_with_the_same_first_name_are_asked_about(self):
        chat = self.add("add ann to Camp", contact_ids=self.ids[:1])
        self.assertIn("Which contact do you mean", chat["messages"][-1]["content"])
        self.assertEqual(self.mailed(), set())
        self.add("add Ann Cruz to Camp", contact_ids=self.ids[1:2])
        self.assertEqual(self.mailed(), {"cruz@x.io"})

    def test_removed_people_return_only_when_named(self):
        self.add("add Ben Tan to Camp", contact_ids=self.ids[2:])
        self.request("DELETE", f"/api/campaigns/{self.cid}/people/{self.ids[2]}")
        self.add("draft for the rest", contact_ids=self.ids[1:])
        self.assertEqual(self.mailed(), {"cruz@x.io"})
        self.add("put Ben Tan back in Camp", contact_ids=self.ids[2:])
        self.assertEqual(self.mailed(), {"cruz@x.io", "ben@x.io"})

    def test_the_from_address_is_never_a_recipient(self):
        self.ok("draft for everyone in Camp from me@acme.io",
                {"type": "set_campaign_from", "campaign_id": self.cid, "from_email": "me@acme.io"},
                {"type": "generate_drafts", "campaign_id": self.cid})
        self.assertNotIn("me@acme.io", str(self.get("/api/contacts")[1]))

    def test_unknown_people_never_widen_to_everyone(self):
        for who in ({"contact_ids": [9999]}, {"contact_ids": 5}, {"contact_ids": "all"},
                    {"contact_ids": [True]}, {"emails": [None]}, {"emails": {"a": 1}}, {}):
            self.add("add them to Camp", **who)
            self.assertEqual(self.mailed(), set(), who)

    def test_draft_edits_still_follow_the_drafting(self):
        chat = self.ok("draft for ben@x.io in Camp and change the subject to Yo",
                       {"type": "generate_drafts", "campaign_id": self.cid, "emails": ["ben@x.io"]},
                       {"type": "edit_draft", "campaign_id": self.cid, "contact_id": self.ids[2],
                        "subject": "Yo"})
        self.assertEqual([m["subject"] for m in self.get("/api/messages")[1]["messages"]], ["Yo"],
                         chat["messages"][-1])

    def test_blocked_people_are_not_drafted(self):
        self.post("/api/suppressions", {"email": "ben@x.io", "reason": "manual"})
        self.add("add ben@x.io to Camp", emails=["ben@x.io"])
        self.assertEqual(self.mailed(), set())


class NovaApprovalTest(NovaTestBase):
    def setUp(self):
        super().setUp()
        self.ids = [self.post("/api/contacts", {"first_name": n, "email": n + "@x.io"})[1]["id"]
                    for n in ("ann", "ben", "cal")]
        self.cid = self.post("/api/campaigns", {
            "name": "Camp", "from_email": "me@acme.io", "from_name": "Me",
            "quiet_start": "00:00", "quiet_end": "00:00",
            "steps": [{"subject": "Hi {{first_name}}", "body": "Hello", "wait_days": 0}]})[1]["id"]

    def draft(self):
        self.post(f"/api/campaigns/{self.cid}/generate", {"contact_ids": self.ids})
        return sorted(self.mail(), key=lambda m: m["contact_id"])

    def mail(self):
        return self.get(f"/api/messages?campaign_id={self.cid}")[1]["messages"]

    def statuses(self):
        return {m["email"][:3]: m["status"] for m in self.mail()}

    def ask_to_send(self, chat=None):
        return self.ok("send the Camp emails",
                       {"type": "approve_and_send", "campaign_id": self.cid}, chat=chat)

    def review(self, chat):
        pid = max(int(i) for i in chat["proposals"])
        status, card, _, _ = self.get(f"/api/assistant/proposals/{pid}")
        self.assertEqual(status, 200, card)
        return card

    def card(self, chat):
        return chat["proposals"][max(chat["proposals"], key=int)]

    def test_removing_from_a_campaign_keeps_the_contact(self):
        self.draft()
        ann = self.ids[0]
        act = {"type": "remove_from_campaign", "campaign_id": self.cid, "contact_id": ann}
        chat = self.ok("remove ann from Camp", act)
        self.assertIn("still in your contacts", str(chat["messages"][-1]))
        self.assertEqual(set(self.statuses()), {"ben", "cal"})
        self.assertEqual(self.get(f"/api/contacts/{ann}")[0], 200)

    def test_deleting_waits_for_the_card_not_for_a_yes(self):
        lid = self.post("/api/lists", {"name": "Scratch", "contact_ids": self.ids})[1]["id"]
        delete = {"type": "delete_list", "list_id": lid}
        chat = self.ok("delete the Scratch list", delete, reply="Done, deleted it.")
        card = self.card(chat)
        self.assertEqual((card["status"], card["title"]), ("pending", "Delete the list “Scratch”?"))
        self.assertIn("3 contacts", card["lines"][0])
        self.assertNotIn("deleted it", chat["messages"][-1]["content"])
        # Agreeing in words, in any chat, only produces a fresh card.
        old = card["id"]
        chat = self.ok("yes", delete, chat=chat)
        self.assertEqual(chat["proposals"][str(old)]["status"], "replaced")
        self.assertIn("Scratch", self.lists())
        self.assertEqual(self.decide(chat, "approve", old)[0], 409)
        status, chat = self.decide(chat, "approve")
        self.assertEqual(status, 200, chat)
        self.assertNotIn("Scratch", self.lists())
        self.assertEqual(self.card(chat)["status"], "done")
        self.assertIn("Deleted the list", chat["messages"][-1]["content"])
        # Once only.
        self.assertEqual(self.decide(chat, "approve")[0], 409)

    def test_every_destructive_action_is_gated(self):
        for action in ({"type": "delete_contact", "contact_id": self.ids[0]},
                       {"type": "delete_campaign", "campaign_id": self.cid},
                       {"type": "suppress_address", "email": "ann@x.io"}):
            with self.subTest(action["type"]):
                chat = self.ok("please do it to ann", action)
                self.assertEqual(self.card(chat)["status"], "pending")
        self.assertEqual(len(self.get("/api/contacts")[1]["contacts"]), 3)
        self.assertEqual(len(self.get("/api/campaigns")[1]["campaigns"]), 1)
        self.assertEqual(self.get("/api/suppressions")[1]["suppressions"], [])

    def test_cancel_expiry_change_and_refresh(self):
        lid = self.post("/api/lists", {"name": "L"})[1]["id"]
        delete = {"type": "delete_list", "list_id": lid}
        chat = self.decide(self.ok("delete list L", delete), "cancel")[1]
        self.assertEqual(self.card(chat)["status"], "cancelled")
        self.assertTrue(chat["messages"][-1]["settled"])    # not repeated under the card
        self.assertEqual(self.decide(chat, "approve")[0], 409)
        # The audience changed: refused, with a current card to check instead.
        chat = self.ok("delete list L", delete, chat=chat)
        old = self.card(chat)["id"]
        self.post(f"/api/lists/{lid}/contacts", {"contact_ids": self.ids[:1]})
        status, chat = self.decide(chat, "approve")
        self.assertEqual((status, chat["proposals"][str(old)]["status"]), (200, "stale"))
        self.assertEqual(self.card(chat)["status"], "pending")
        self.assertIn("1 contact.", self.card(chat)["lines"][0])
        self.assertIn("L", self.lists())
        # Expired: the same.
        self.db("UPDATE nova_proposals SET expires=1 WHERE status='pending'")
        chat = self.get(f"{PATH}/{chat['id']}")[1]
        self.assertEqual(self.card(chat)["status"], "expired")
        status, chat = self.decide(chat, "approve")
        self.assertIn("expired", chat["messages"][-1]["content"])
        self.assertIn("L", self.lists())
        self.assertEqual(self.decide(chat, "approve")[0], 200)
        self.assertNotIn("L", self.lists())

    def test_card_belongs_to_one_member_and_one_chat(self):
        lid = self.post("/api/lists", {"name": "L"})[1]["id"]
        chat = self.ok("delete list L", {"type": "delete_list", "list_id": lid})
        pid = self.card(chat)["id"]
        self.model = {"reply": "hi"}
        elsewhere = self.ok("hello")
        self.assertEqual(self.decide(elsewhere, "approve", pid)[0], 404)
        self.cookie = self.other_member()
        self.assertEqual(self.get(f"/api/assistant/proposals/{pid}")[0], 404)
        theirs = self.post(PATH, {"workspace": "other@example.com", "text": "hi"})[1]
        self.assertEqual(self.post(f"{PATH}/{theirs['id']}", {
            "workspace": "other@example.com", "revision": theirs["revision"],
            "proposal": pid, "decision": "approve"})[0], 404)

    def test_send_covers_exactly_the_reviewed_emails(self):
        a, b, c = self.draft()
        self.post(f"/api/messages/{c['id']}/approve", {
            "expected_revision": c["revision"], "expected_recipient": "cal@x.io"})
        chat = self.ask_to_send()
        self.assertEqual((self.sent, self.card(chat)["count"]), ([], 2))
        self.assertEqual(self.statuses(), {"ann": "pending_approval", "ben": "pending_approval",
                                           "cal": "approved"})
        card = self.review(chat)
        self.assertEqual([(i["recipient"], i["subject"], i["body"]) for i in card["items"]],
                         [("ann@x.io", "Hi ann", "Hello"), ("ben@x.io", "Hi ben", "Hello")])
        # Nothing chosen, something never shown, or a doctored item: refused.
        for items in (None, [], [{"id": c["id"], "revision": 1, "recipient": "cal@x.io"}],
                      [dict(card["items"][0], recipient="evil@x.io")]):
            self.assertIn(self.decide(chat, "approve", items=items)[0], (400, 409))
        self.assertEqual(self.sent, [])
        status, chat = self.decide(chat, "approve", items=card["items"][:1],
                                   request_id="send-just-ann")
        self.assertEqual((status, self.sent), (200, [("ann@x.io", "Hi ann")]))
        self.assertIn("Sent 1 email", chat["messages"][-1]["content"])
        # Unchosen and separately approved mail stay exactly where they were.
        self.assertEqual(self.statuses(), {"ann": "sent", "ben": "pending_approval",
                                           "cal": "approved"})
        self.assertEqual(self.post(f"{PATH}/{chat['id']}", {
            "workspace": ME, "revision": 0, "proposal": card["id"], "decision": "approve",
            "items": card["items"][:1], "request_id": "send-just-ann"})[:2], (200, chat))
        self.assertEqual(self.decide(chat, "approve", items=card["items"])[0], 409)
        self.assertEqual(len(self.sent), 1)

    def test_card_only_mentions_quiet_hours_that_exist(self):
        from outreach import nova
        camp = {"quiet_start": "21:00", "quiet_end": "08:00", "timezone": "Asia/Manila"}
        self.assertEqual(nova._quiet(camp), ", outside quiet hours 9:00 PM – 8:00 AM (Asia/Manila)")
        self.assertEqual(nova._quiet(dict(camp, quiet_end="21:00")), "")

    def test_changed_draft_or_recipient_is_not_sent(self):
        a, b, c = self.draft()
        chat = self.ask_to_send()
        items = self.review(chat)["items"]
        self.request("PUT", f"/api/messages/{a['id']}", {
            "subject": "New", "body": "New", "expected_revision": a["revision"]})
        self.request("PUT", f"/api/contacts/{self.ids[1]}", {"email": "ben2@x.io"})
        again = self.review(chat)
        self.assertEqual((len(again["items"]), again["changed"]), (1, 2))
        status, chat = self.decide(chat, "approve", items=items)
        self.assertEqual((status, self.sent), (200, [("cal@x.io", "Hi cal")]))
        self.assertIn("2 not approved", chat["messages"][-1]["content"])
        # A new sender means the review was of something else.
        chat = self.ask_to_send(chat)
        items = self.review(chat)["items"]
        self.request("PUT", f"/api/campaigns/{self.cid}", {"from_email": "x@acme.io"})
        chat = self.decide(chat, "approve", items=items)[1]
        self.assertIn("Something changed", chat["messages"][-1]["content"])
        self.assertEqual(len(self.sent), 1)

    def test_no_sender_means_nothing_is_approved(self):
        from outreach.api import ApiError
        self.draft()
        chat = self.ask_to_send()
        items = self.review(chat)["items"]
        with patch("outreach.api._resolve_live_send_fn", side_effect=ApiError(400, "No sender.")):
            self.assertEqual(self.decide(chat, "approve", items=items)[0], 409)
            self.assertEqual(self.post(f"/api/campaigns/{self.cid}/approve-send", {
                "live": True, "items": [{"id": i["id"], "expected_revision": i["revision"],
                                         "expected_recipient": i["recipient"]}
                                        for i in items]})[0], 400)
            out = self.ask_to_send()
            self.assertNotIn("proposals", out)
            self.assertIn("No sender.", out["messages"][-1]["content"])
        self.assertEqual(set(self.statuses().values()), {"pending_approval"})
        # The card is still good once a sender works.
        self.assertEqual(self.decide(chat, "approve", items=items)[0], 200)
        self.assertEqual(len(self.sent), 3)

    def test_refused_and_suppressed_mail_is_reported_not_faked(self):
        self.draft()
        self.post("/api/suppressions", {"email": "ann@x.io"})
        chat = self.ask_to_send()
        self.assertEqual(self.card(chat)["count"], 2)
        self.assertIn("1 draft left out", " ".join(self.card(chat)["lines"]))
        self.fail_send = True
        chat = self.decide(chat, "approve", items=self.review(chat)["items"])[1]
        out = chat["messages"][-1]
        self.assertIn("Sent 0 emails", out["content"])
        self.assertIn("2 not sent", out["content"])
        self.assertEqual(out["results"][0]["status"], "held")
        self.assertEqual(self.statuses()["ben"], "approved")

    def test_interrupted_send_is_reconciled(self):
        a, b, c = self.draft()
        chat = self.ask_to_send()
        pid = self.card(chat)["id"]
        self.db("UPDATE messages SET status='sent' WHERE id=?", a["id"])
        self.db("UPDATE nova_proposals SET status='running'")
        self.db("INSERT INTO nova_turns(user_id,workspace,request_id,thread_id,status,text,"
                "outcomes,beat) VALUES(1,?,'cut-off-send',?,'running','',?,1)", ME, chat["id"],
                json.dumps([{"type": "approve_and_send", "status": "running",
                             "text": "Sending emails…", "proposal": pid}]))
        self.db("UPDATE nova_threads SET turn_id=(SELECT id FROM nova_turns WHERE "
                "request_id='cut-off-send')")
        chat = self.get(f"{PATH}/{chat['id']}")[1]
        self.assertIn("1 of 3 emails are recorded as sent", chat["messages"][-1]["content"])
        self.assertEqual(self.card(chat)["status"], "unknown")
        self.assertEqual(self.decide(chat, "approve", items=[])[0], 409)
        self.assertEqual(self.sent, [])

    def test_activation_that_releases_mail_needs_the_card(self):
        a, b, c = self.draft()
        on = {"type": "set_campaign_status", "campaign_id": self.cid, "status": "active"}
        status = lambda: self.get(f"/api/campaigns/{self.cid}")[1]["status"]
        self.ok("activate Camp", on)            # only unapproved drafts: nothing can go out
        self.assertEqual(status(), "active")
        self.request("PUT", f"/api/campaigns/{self.cid}", {"status": "paused"})
        approve = lambda m: self.post(f"/api/messages/{m['id']}/approve", {
            "expected_revision": m["revision"], "expected_recipient": m["email"]})
        approve(a)
        chat = self.ok("activate Camp", on)
        self.assertEqual(status(), "paused")
        self.assertIn("1 approved email will start", self.card(chat)["lines"][0].replace(
            "email will", "email will"))
        approve(b)                              # more would go out than was shown
        chat = self.decide(chat, "approve")[1]
        self.assertEqual(status(), "paused")
        self.assertIn("2 approved emails", self.card(chat)["lines"][0])
        self.decide(chat, "approve")
        self.assertEqual(status(), "active")

    def test_activation_that_releases_approved_followups_needs_the_card(self):
        self.draft()
        self.request("PUT", f"/api/campaigns/{self.cid}", {"steps": [
            {"subject": "1", "body": "b"}, {"subject": "2", "body": "b", "wait_days": 0}]})
        self.db("UPDATE messages SET status='sent', sent_at='2026-01-01T00:00:00+00:00'")
        on = {"type": "set_campaign_status", "campaign_id": self.cid, "status": "active"}
        url = f"/api/campaigns/{self.cid}"
        self.request("PUT", url, {"status": "paused"})
        items = [{k: i[k] for k in ("contact_id", "step", "recipient", "key")}
                 for i in self.get(url + "/followups")[1]["items"]]
        self.assertEqual(self.post(url + "/followups/approve", {"items": items})[1]["approved"], 3)
        chat = self.ok("activate Camp", on)
        self.assertEqual(self.get(url)[1]["status"], "paused")
        self.assertIn("3 approved emails", self.card(chat)["lines"][0])

    def test_failed_send_is_reported_and_retried_by_its_owner_only(self):
        self.draft()
        mid = self.get(f"/api/messages?campaign_id={self.cid}")[1]["messages"][0]["id"]
        self.db("UPDATE messages SET status='approved', approved_recipient=(SELECT email FROM "
                "contacts WHERE id=contact_id), send_error='Couldn’t reach it', send_attempts=3 "
                "WHERE id=?", mid)
        path = f"/api/campaigns/{self.cid}/retry"
        issue = lambda: {m["id"]: m.get("issue") for m in self.get(
            f"/api/messages?campaign_id={self.cid}")[1]["messages"]}[mid]
        self.assertEqual(issue(), {"state": "failed", "text": "Couldn’t reach it"})
        self.assertEqual(self.get("/api/campaigns")[1]["campaigns"][0]["stats"]["failed"], 1)
        self.assertEqual(self.post(path, {"ids": ["x"]})[0], 400)
        self.assertEqual(self.post(path, {"ids": [mid + 999]})[1], {"retried": 0})
        mine, self.cookie = self.cookie, self.other_member()
        self.assertEqual(self.post(path, {})[0], 404)
        self.cookie = mine
        self.assertEqual(self.post(path, {"ids": [mid]})[1], {"retried": 1})
        self.assertIsNone(issue())

    def test_batch_approval_stays_in_its_campaign_and_workspace(self):
        a, b, c = self.draft()
        other = self.post("/api/campaigns", {"name": "Other"})[1]["id"]
        item = {"id": a["id"], "expected_revision": a["revision"],
                "expected_recipient": "ann@x.io"}
        r = self.post(f"/api/campaigns/{other}/approve-send", {"live": True, "items": [item]})[1]
        self.assertEqual((r["approved"], r["held_review"][0]["reason"]), ([], "ineligible"))
        conn = self.httpd.RequestHandlerClass.conn
        models.set_actor("other@example.com")
        try:
            with self.assertRaises(ValueError):
                models.approve_message(conn, a["id"], a["revision"], "ann@x.io")
            self.assertEqual(models.approve_batch(
                conn, self.cid, [(a["id"], a["revision"], "ann@x.io")])[0], [])
        finally:
            models.set_actor(None)
        self.assertEqual(set(self.statuses().values()), {"pending_approval"})


class NovaAudienceTest(NovaTestBase):
    def setUp(self):
        super().setUp()
        self.ids = [self.post("/api/contacts", {"first_name": n, "email": n + "@x.io"})[1]["id"]
                    for n in ("ann", "ben", "cal")]
        self.cid = self.post("/api/campaigns", {"name": "Camp"})[1]["id"]
        self.vip = self.post("/api/lists", {"name": "VIPs", "contact_ids": self.ids[:2]})[1]["id"]
        self.draft = {"type": "generate_drafts", "campaign_id": self.cid}
        self.step = {"type": "create_first_step", "campaign_id": self.cid,
                     "subject": "Hi", "body": "Hello"}

    def drafted(self):
        return sorted(m["email"][:3] for m in
                      self.get(f"/api/messages?campaign_id={self.cid}")[1]["messages"])

    def test_unstated_audience_is_asked_once_with_choices(self):
        chat = self.ok("create the drafts", self.step, self.draft)
        msg = chat["messages"][-1]
        self.assertEqual((msg["content"], msg["choices"]), ("Who should I draft for?", [
            "Everyone (3 contacts)", "The list “VIPs”"]))
        self.assertEqual(self.drafted(), [])
        out = self.ok(msg["choices"][1], self.step, self.draft, chat=chat)["messages"][-1]
        self.assertEqual(self.drafted(), ["ann", "ben"])
        card = out["results"][-1]
        self.assertEqual((card["title"], card["about"], card["href"]),
                         ("2 drafts ready", "Camp · VIPs", "#/review"))

    def test_audience_carries_over_to_a_follow_up(self):
        chat = self.ok("I want to email the VIPs list")
        self.ok("go ahead and draft", self.step, self.draft, chat=chat)
        self.assertEqual(self.drafted(), ["ann", "ben"])

    def test_exclusions_are_honoured_or_asked_about(self):
        text = "draft for everyone except ben"
        out = self.ok(text, self.step, self.draft)["messages"][-1]["content"]
        self.assertIn("leave out", out)
        out = self.ok(text, self.step, dict(self.draft, exclude_contact_ids=[99999]))
        self.assertEqual(self.drafted(), [])
        self.ok(text, self.step, dict(self.draft, exclude_contact_ids=[self.ids[1]]))
        self.assertEqual(self.drafted(), ["ann", "cal"])

    def test_same_named_campaigns_are_asked_about(self):
        self.post("/api/campaigns", {"name": "camp"})
        msg = self.ok("draft for everyone in Camp", self.step, self.draft)["messages"][-1]
        self.assertIn("There are 2 campaigns", msg["content"])
        self.assertEqual((len(msg["choices"]), self.drafted()), (2, []))

    def test_prompt_carries_only_what_the_request_needs(self):
        self.ok("draft for everyone", self.step, self.draft)
        self.model = {"reply": "ok"}
        self.ok("How many campaigns are active?", open_campaign_id=self.cid)
        self.assertNotIn("@x.io", self.prompt)
        self.assertNotIn("Hello", self.prompt.split("open_campaign_detail")[1].split('"drafts"')[1])
        self.ok("make the drafts shorter", open_campaign_id=self.cid)
        self.assertIn("Hello", self.prompt)
        self.ok("what is ann's email address?")
        self.assertIn("ann@x.io", self.prompt)
        self.ok("x" * 3900 + " THE END")
        self.assertIn("THE END", self.prompt)

    def test_large_workspace_still_finds_what_is_named(self):
        with patch("outreach.models.list_contacts", return_value=[]):
            snap = None
            models.set_actor(ME)
            try:
                snap = assistant._snapshot(self.httpd.RequestHandlerClass.conn, "delete ben please")
            finally:
                models.set_actor(None)
        self.assertEqual([p["name"] for p in snap["people"]], ["ben"])
        for i in range(27):
            self.post("/api/lists", {"name": f"A{i:02}"})
        self.ok("rename the VIPs list to Top", {"type": "rename_list", "list_id": self.vip,
                                                "name": "Top"})
        self.assertIn("Top", self.lists())


class ProviderCardTest(unittest.TestCase):
    def test_updates_page_is_loaded_and_newest_first(self):
        # The sidebar badge compares the first entry's id, so order matters.
        import re
        from outreach import assistant, config
        read = lambda f: (config.WEB_DIR / f).read_text(encoding="utf-8")
        ids = re.findall(r'\{ id: "(\d{4}-\d\d-\d\d)"', read("js/updates.js"))
        self.assertTrue(ids)
        self.assertEqual(ids, sorted(set(ids), reverse=True))
        self.assertIn('src="/js/updates.js"', read("index.html"))
        self.assertIn("#/updates", assistant._NAV_ROUTES)

    def test_every_provider_has_a_card_and_a_logo(self):
        from outreach import config, drafter
        cards = (config.WEB_DIR / "js/providers.js").read_text(encoding="utf-8")
        for p in drafter._PROVIDERS:
            with self.subTest(p):
                self.assertRegex(cards, rf"(?m)^  {p}: \[")
                self.assertTrue((config.WEB_DIR / f"img/ai/{p}.svg").is_file())


class NovaUpgradeTest(unittest.TestCase):
    def test_old_chats_gain_a_revision(self):
        from outreach import migrations
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE nova_threads(id INTEGER PRIMARY KEY, messages TEXT)")
        conn.execute("INSERT INTO nova_threads(messages) VALUES('[]')")
        for _ in range(2):      # safe to repeat
            migrations._m18_nova_turns(conn)
        self.assertEqual(conn.execute("SELECT revision,turn_id FROM nova_threads").fetchone(),
                         (0, None))
        conn.close()


class NovaFilesTurnTest(NovaTestBase):
    def item(self, name, raw):
        return {"name": name, "data": base64.b64encode(raw).decode()}

    def file_body(self, items, text=None, **extra):
        body = {"workspace": ME, "files": items}
        if text is not None:
            body["text"] = text
        body.update(extra)
        return body

    def test_files_turn_reply_and_icp_action(self):
        raw = (b"Customer: dental clinics in Austin, Texas. "
               b"Reach jo@acme.com or 555-123-4567.")
        self.model = {"reply": "These are dental clinics.",
                      "icp": {"description": "Dental clinics in Austin.",
                              "keyword": "dentist", "location": "Austin"}}
        status, chat, _, _ = self.post(
            PATH, self.file_body([self.item("notes.txt", raw)],
                                 text="Who should I target?"))
        self.assertEqual(status, 200, chat)
        user, reply = chat["messages"][-2], chat["messages"][-1]
        self.assertEqual((user["role"], user["content"], user["files"]),
                         ("user", "Who should I target?", ["notes.txt"]))
        self.assertEqual(reply["icp"], {"description": "Dental clinics in Austin.",
                                        "keyword": "dentist", "location": "Austin"})
        self.assertEqual(reply["actions"], [{
            "type": "navigate", "href": "#/prospect",
            "label": "Find prospects like this"}])
        self.assertIn("BEGIN FILE CONTENT", self.prompt)
        self.assertIn("Customer: dental clinics in Austin", self.prompt)
        self.assertNotIn("jo@acme.com", self.prompt)
        self.assertNotIn("555-123-4567", self.prompt)

    def test_empty_text_with_files_gets_default_message(self):
        self.model = {"reply": "Read it."}
        status, chat, _, _ = self.post(
            PATH, self.file_body([self.item("notes.txt", b"hello")]))
        self.assertEqual(status, 200, chat)
        self.assertEqual(chat["messages"][0]["content"],
                         "Analyze these files and work out my ideal customer.")

    def test_actions_from_model_are_never_run_on_a_files_turn(self):
        contact = self.post("/api/contacts", {"first_name": "Ann", "email": "ann@x.io"})[1]["id"]
        self.model = {"reply": "I deleted Ann.", "actions": [
            {"type": "delete_contact", "contact_id": contact}]}
        status, chat, _, _ = self.post(
            PATH, self.file_body([self.item("notes.txt", b"hello")], text="do it"))
        self.assertEqual(status, 200, chat)
        self.assertIn("Nothing was changed by this message.",
                      chat["messages"][-1]["content"])
        self.assertEqual(self.get(f"/api/contacts/{contact}")[0], 200)
        self.assertNotIn("results", chat["messages"][-1])

    def test_file_names_stored_but_contents_never_written_anywhere(self):
        marker = "TOPSECRETMARKER42"
        raw = (marker + "\n").encode() * 20
        b64 = base64.b64encode(raw).decode()
        self.model = {"reply": "I read it."}
        status, chat, _, _ = self.post(
            PATH, self.file_body([self.item("notes.txt", raw)], text="read"))
        self.assertEqual(status, 200, chat)
        self.assertEqual(chat["messages"][0]["files"], ["notes.txt"])
        conn = sqlite3.connect(self.db_path)
        try:
            if isinstance(conn, sqlite3.Connection):
                tables = [r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")]
            else:
                tables = [r[0] for r in conn.execute(
                    "SELECT table_name AS name FROM information_schema.tables "
                    "WHERE table_schema = current_schema()")]
            dump = []
            for t in tables:
                for row in conn.execute(f'SELECT * FROM "{t}"'):
                    dump.append(str(tuple(row)))
        finally:
            conn.close()
        blob = "\n".join(dump)
        self.assertNotIn(marker, blob)
        self.assertNotIn(b64, blob)
        self.assertNotIn(marker, json.dumps(chat))

    def test_json_turn_with_refused_pem_answers_and_keeps_pem_out(self):
        marker = "PEMSECRETMARKER97"
        pem = (f"-----BEGIN PRIVATE KEY-----\n{marker}\n-----END PRIVATE KEY-----\n").encode()
        rows = ('[{"company":"Acme","city":"Cebu",'
                '"email":"jo@acme.example","phone":"555-123-4567"}]').encode()
        self.model = {"reply": "Acme is a clinic in Cebu."}
        status, chat, _, _ = self.post(
            PATH, self.file_body([self.item("data.json", rows),
                                  self.item("secret.pem", pem)], text="What is this?"))
        self.assertEqual(status, 200, chat)
        reply = chat["messages"][-1]["content"]
        self.assertIn("Acme is a clinic in Cebu.", reply)
        self.assertIn("I couldn't read secret.pem:", reply)
        self.assertIn("may hold passwords or keys", reply)
        self.assertIn("Acme", self.prompt)
        self.assertIn("Cebu", self.prompt)
        self.assertNotIn("jo@acme.example", self.prompt)
        self.assertNotIn("555-123-4567", self.prompt)
        self.assertNotIn(marker, self.prompt)
        self.assertNotIn("BEGIN PRIVATE KEY", self.prompt)
        self.assertNotIn(marker, json.dumps(chat))
        conn = sqlite3.connect(self.db_path)
        try:
            if isinstance(conn, sqlite3.Connection):
                tables = [r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")]
            else:
                tables = [r[0] for r in conn.execute(
                    "SELECT table_name AS name FROM information_schema.tables "
                    "WHERE table_schema = current_schema()")]
            dump = []
            for t in tables:
                for row in conn.execute(f'SELECT * FROM "{t}"'):
                    dump.append(str(tuple(row)))
        finally:
            conn.close()
        blob = "\n".join(dump)
        self.assertNotIn(marker, blob)
        self.assertNotIn("BEGIN PRIVATE KEY", blob)

    def test_same_request_id_returns_first_answer_with_one_model_call(self):
        calls = []

        def answer(prompt):
            calls.append(prompt)
            return {"reply": "Only once."}
        self.model = answer
        body = self.file_body([self.item("notes.txt", b"hello")], text="read",
                              request_id="files-once-123")
        status1, chat1, _, _ = self.post(PATH, body)
        status2, chat2, _, _ = self.post(PATH, body)
        self.assertEqual((status1, status2), (200, 200))
        self.assertEqual(chat1, chat2)
        self.assertEqual(len(calls), 1)

    def test_stale_revision_conflict_changes_nothing(self):
        chat = self.ok("hello")
        calls = []
        self.model = lambda prompt: (calls.append(prompt), {"reply": "new"})[1]
        status, body, _, _ = self.post(f"{PATH}/{chat['id']}", self.file_body(
            [self.item("notes.txt", b"hello")], text="look", revision=0))
        self.assertEqual(status, 409, body)
        self.assertEqual(body.get("code"), "conflict")
        self.assertEqual(calls, [])
        self.assertEqual(len(self.get(f"{PATH}/{chat['id']}")[1]["messages"]), 2)

    def test_bad_files_refused_400_with_no_turn_or_chat_left(self):
        before = sqlite3.connect(self.db_path).execute(
            "SELECT COUNT(*) FROM nova_turns").fetchone()[0]
        status, body, _, _ = self.post(PATH, {
            "workspace": ME, "text": "hi",
            "files": [{"name": "evil.exe", "data": base64.b64encode(b"x").decode()}]})
        self.assertEqual(status, 400, body)
        self.assertIn("error", body)
        self.assertEqual(self.get(PATH)[1]["threads"], [])
        conn = sqlite3.connect(self.db_path)
        try:
            after = conn.execute("SELECT COUNT(*) FROM nova_turns").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(after, before)

    def test_files_with_a_decision_refused_400(self):
        chat = self.ok("hello")
        calls = []
        self.model = lambda prompt: (calls.append(prompt), {"reply": "x"})[1]
        status, body, _, _ = self.post(f"{PATH}/{chat['id']}", self.file_body(
            [self.item("notes.txt", b"hello")], text="", revision=chat["revision"],
            proposal=1, decision="approve"))
        self.assertEqual(status, 400, body)
        self.assertEqual(calls, [])

    def test_no_ai_key_refused_for_files(self):
        with patch("outreach.drafter.is_enabled", return_value=False):
            status, body, _, _ = self.post(
                PATH, self.file_body([self.item("notes.txt", b"hello")], text="hi"))
        self.assertEqual(status, 400, body)
        self.assertIn("AI key", body["error"])
        self.assertEqual(self.get(PATH)[1]["threads"], [])

    def test_later_turn_sees_attached_names_in_prompt(self):
        self.model = {"reply": "It is about dental clinics."}
        status, first, _, _ = self.post(
            PATH, self.file_body([self.item("notes.txt", b"dental clinics")],
                                 text="Look at this doc"))
        self.assertEqual(status, 200, first)
        self.model = {"reply": "ok"}
        self.ok("What else?", chat=first)
        self.assertIn("User: Look at this doc [Attached: notes.txt]", self.prompt)


class ModelCallTest(unittest.TestCase):
    def _fail(self, cause):
        try:
            raise drafter.DraftError("model request failed: key sk-1") from cause
        except drafter.DraftError as e:
            return drafter.friendly_error(e)

    def test_errors_are_plain_and_leak_nothing(self):
        http = lambda code: urllib.error.HTTPError("https://x", code, "sk-1", {}, None)
        for cause, expected in ((http(401), "rejected the saved key"), (http(429), "limiting"),
                                (http(404), "selected model"), (http(503), "having trouble"),
                                (TimeoutError(), "too long"), (urllib.error.URLError("x"), "reach"),
                                (ValueError("x"), "couldn't use")):
            out = self._fail(cause)
            self.assertIn(expected, out)
            self.assertNotIn("sk-1", out)

    def test_time_budget_caps_calls_and_ends(self):
        with drafter.time_budget(5):
            self.assertLessEqual(drafter._time_left(), 5)
        with drafter.time_budget(0), self.assertRaises(drafter.DraftError):
            drafter._time_left()
        self.assertGreater(drafter._time_left(), 5)

    def test_odd_provider_shapes_raise_a_handled_error(self):
        class Resp:
            def __init__(self, data): self.data = json.dumps(data).encode()
            def __enter__(self): return self
            def __exit__(self, *a): pass
            def read(self): return self.data
        for data in ([], {"content": 5}, {"choices": [{"message": {"content": [1]}}]}, 7):
            with patch("urllib.request.urlopen", return_value=Resp(data)):
                with self.assertRaises(drafter.DraftError):
                    drafter._anthropic_call("s", "p", "k", "m")
                with self.assertRaises(drafter.DraftError):
                    drafter._openai_compatible_call("https://x", "s", "p", "k", "m")


if __name__ == "__main__":
    unittest.main()


class NovaCampaignPeopleTest(NovaTestBase):
    """Nova records explicitly named people in campaign_people, keeps drafts
    inside that audience, and never sends custom variable values to the model."""

    def test_explicit_people_are_recorded_and_later_drafts_stay_inside(self):
        for n in ("ann", "ben", "cal"):
            self.post("/api/contacts", {"first_name": n, "email": n + "@x.io"})
        contact_ids = {c["email"]: c["id"] for c in
                       self.get("/api/contacts")[1]["contacts"]}
        cid = self.post("/api/campaigns", {
            "name": "Camp", "steps": [{"subject": "Hi {{first_name}}", "body": "Hello"}]})[1]["id"]
        # One explicit email and one explicit contact id.
        chat = self.ok("add ann to Camp",
                       {"type": "add_to_campaign", "campaign_id": cid,
                        "emails": ["ann@x.io"]})
        self.assertNotIn("isn’t a valid", chat["messages"][-1]["content"])
        self.ok("draft for ben", {"type": "generate_drafts", "campaign_id": cid,
                                  "contact_ids": [contact_ids["ben@x.io"]]})
        people = self.get(f"/api/campaigns/{cid}/people")[1]
        self.assertTrue(people["own_people"])
        self.assertEqual({p["email"] for p in people["people"]},
                         {"ann@x.io", "ben@x.io"})
        # A later generate_drafts without names stays inside those people and
        # never widens to cal.
        self.ok("draft again", {"type": "generate_drafts", "campaign_id": cid})
        emails = {m["email"] for m in
                  self.get(f"/api/messages?campaign_id={cid}")[1]["messages"]}
        self.assertEqual(emails, {"ann@x.io", "ben@x.io"})

    def test_snapshot_lists_custom_variable_names_only_and_backup_syntax(self):
        self.post("/api/contacts", {
            "first_name": "Ann", "email": "ann@x.io",
            "custom": {"pain_point": "SECRET-CUSTOM-VALUE"}})
        self.ok("hello")
        self.assertIn("pain_point", self.prompt)
        self.assertIn("allowed_tokens", self.prompt)
        self.assertIn("{{first_name|there}}", self.prompt)
        self.assertNotIn("SECRET-CUSTOM-VALUE", self.prompt)
        self.assertIn("{{first_name|there}}", assistant._SYSTEM)
        snap = None
        models.set_actor(ME)
        try:
            snap = assistant._snapshot(self.httpd.RequestHandlerClass.conn)
        finally:
            models.set_actor(None)
        self.assertIn("pain_point", snap["custom_variables"])
        self.assertIn("pain_point", snap["allowed_tokens"])
        self.assertNotIn("SECRET-CUSTOM-VALUE", json.dumps(snap))


class NovaReviewRound1Test(NovaTestBase):
    """Review round 1: suppressed new addresses and not_found ids."""

    def test_new_suppressed_address_is_reported_clearly(self):
        self.post("/api/suppressions", {"email": "blocked@x.io", "reason": "manual"})
        cid = self.post("/api/campaigns", {
            "name": "Camp", "steps": [{"subject": "Hi", "body": "Hello"}]})[1]["id"]
        chat = self.ok("add blocked@x.io to Camp",
                       {"type": "add_to_campaign", "campaign_id": cid,
                        "emails": ["blocked@x.io"]})
        reply = chat["messages"][-1]["content"]
        self.assertIn("do-not-email", reply)
        self.assertNotIn("not a valid address", reply)
        self.assertNotIn("blocked@x.io", str(self.get("/api/contacts")[1]))
        self.assertEqual(self.get(f"/api/messages?campaign_id={cid}")[1]["messages"], [])
        from outreach import api
        conn = self.httpd.RequestHandlerClass.conn
        models.set_actor(ME)
        try:
            ids, added, unusable, suppressed = api._nova_people(
                conn, cid, {"emails": ["bad", "blocked@x.io"]})
        finally:
            models.set_actor(None)
        self.assertEqual((ids, added), ([], []))
        self.assertEqual(unusable, ["bad"])
        self.assertEqual(suppressed, ["blocked@x.io"])

    def test_not_found_contact_ids_never_reach_generate_messages(self):
        from outreach import api
        cid = self.post("/api/campaigns", {"name": "Camp"})[1]["id"]
        conn = self.httpd.RequestHandlerClass.conn
        models.set_actor(ME)
        try:
            ids, added, unusable, suppressed = api._nova_people(
                conn, cid, {"contact_ids": [999999]})
        finally:
            models.set_actor(None)
        self.assertEqual((ids, added, unusable, suppressed), ([], [], [], []))


class NovaChatSpaceTest(NovaTestBase):
    """The chat-space meter matches the compaction limits and counts."""

    def _msgs(self, n, content="x"):
        return [{"role": "user" if i % 2 == 0 else "assistant", "content": content}
                for i in range(n)]

    def test_empty_chat_is_zero_percent(self):
        self.assertEqual(assistant.chat_space([]), {
            "messages": 0, "max_messages": assistant.COMPACT_MAX_MESSAGES, "percent": 0})
        self.assertEqual(assistant.chat_space(None)["percent"], 0)

    def test_count_limited(self):
        n = assistant.COMPACT_MAX_MESSAGES // 2
        space = assistant.chat_space(self._msgs(n))
        self.assertEqual(space["messages"], n)
        self.assertEqual(space["max_messages"], assistant.COMPACT_MAX_MESSAGES)
        self.assertEqual(space["percent"], int(n * 100 / assistant.COMPACT_MAX_MESSAGES))

    def test_length_limited(self):
        space = assistant.chat_space([
            {"role": "user", "content": "x" * (assistant.COMPACT_MAX_CHARS // 2)}])
        self.assertEqual(space["messages"], 1)
        self.assertEqual(space["percent"], 50)
        self.assertGreater(space["percent"],
                           int(space["messages"] * 100 / assistant.COMPACT_MAX_MESSAGES))

    def test_percent_is_capped_at_100(self):
        many = self._msgs(assistant.COMPACT_MAX_MESSAGES + 10)
        self.assertEqual(assistant.chat_space(many)["percent"], 100)
        huge = [{"role": "user", "content": "x" * (assistant.COMPACT_MAX_CHARS * 2)}]
        self.assertEqual(assistant.chat_space(huge)["percent"], 100)

    def test_summary_is_not_counted(self):
        msgs = [{"role": "assistant", "kind": assistant.SUMMARY_KIND,
                 "content": "s" * assistant.COMPACT_MAX_CHARS, "compacted": 30}]
        msgs += self._msgs(2)
        space = assistant.chat_space(msgs)
        self.assertEqual(space["messages"], 2)
        self.assertEqual(space["percent"], int(2 * 100 / assistant.COMPACT_MAX_MESSAGES))

    def test_chat_response_includes_space(self):
        chat = self.ok("hello")
        expected = assistant.chat_space(chat["messages"])
        self.assertEqual(chat["space"], expected)
        fetched = self.get(f"{PATH}/{chat['id']}")[1]
        self.assertEqual(fetched["space"], expected)
        self.assertEqual(fetched["space"]["messages"], 2)
        self.assertEqual(fetched["space"]["max_messages"], assistant.COMPACT_MAX_MESSAGES)
