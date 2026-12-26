"""Nova's chat turns and approvals: what makes a chat safe to retry and keeps
the member, not the model, in charge of consequential actions.

Turns. Each request claims its thread before anything runs, so two tabs can
never act on the same version of a chat. The claim is ``nova_threads.turn_id``;
``revision`` goes up when a turn changes the transcript. Each action is recorded
in ``nova_turns.outcomes`` before and after it runs. A retry with the same
request id returns that outcome instead of acting again, and a turn cut off by
the host is closed with an honest account of how far it got.

Proposals. Deleting, suppressing, sending, and activating a campaign that has
approved mail waiting are never run because the model asked for them. The server
stores the exact scope as a proposal and shows a card. Only a decision on that
card, by the same member in the same chat, runs it, once, and only while the
scope is unchanged. Typing "yes" is an ordinary message.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from datetime import datetime, timezone

from . import api, assistant, config, db as dbmod, filetext, models, scheduler, timezones
from .api import ApiError

LEASE = 180             # seconds without progress before a turn counts as cut off
PROPOSAL_TTL = 30 * 60  # seconds a proposal can be approved
SEND_MAX = 100          # emails one approval card covers
TURN_BUDGET = 75        # seconds of model time per turn; the browser waits 90
COMPACT_RESERVE = 12    # model seconds that must be left to summarise a long chat

_WHERE = " WHERE user_id=? AND workspace=? AND id=?"


class _Lost(Exception):
    """Another request closed this turn; stop before doing anything else."""


def _now() -> int:
    return int(time.time())


def _campaign_types(t):
    return t.endswith("_campaign") or t in (
        "create_first_step", "add_followup", "edit_step", "edit_draft",
        "generate_drafts", "show_drafts", "set_campaign_from",
        "set_campaign_status", "approve_and_send")


# ---- threads ----------------------------------------------------------------

def threads(conn, user_id, method, thread_id, body):
    """Nova conversations, private even between members of one workspace."""
    scope = (user_id, models.current_actor())
    if method == "GET" and thread_id is None:
        rows = conn.execute(
            "SELECT id,title,updated FROM nova_threads WHERE user_id=? AND workspace=? "
            "ORDER BY updated DESC,id DESC", scope).fetchall()
        return {"threads": [dict(r) for r in rows]}
    if method == "POST":
        return _post(conn, scope, thread_id, body)
    if thread_id is None or method not in ("GET", "PUT", "DELETE"):
        raise ApiError(405, "Unsupported chat operation")
    row = _settle(conn, scope, _thread(conn, scope, thread_id))
    if method == "PUT":
        title = api.req_str(body, "title")
        conn.execute("UPDATE nova_threads SET title=?" + _WHERE, (title, *scope, thread_id))
        conn.commit()
        return {"title": title}
    if method == "DELETE":
        gone = conn.execute("DELETE FROM nova_threads" + _WHERE + " AND turn_id IS NULL",
                            (*scope, thread_id))
        conn.commit()
        if not gone.rowcount:
            raise ApiError(409, "Nova is still working in this chat. Delete it when "
                                "the reply arrives.", "busy")
        return {"ok": True}
    return _view(conn, scope, row)


def _thread(conn, scope, thread_id):
    row = conn.execute("SELECT id,title,messages,revision,turn_id FROM nova_threads" + _WHERE,
                       (*scope, thread_id)).fetchone()
    if not row:
        raise ApiError(404, "Chat not found", "gone")
    return row


def _view(conn, scope, row):
    messages = json.loads(row["messages"])
    out = {"id": row["id"], "title": row["title"], "revision": row["revision"],
           "messages": messages, "space": assistant.chat_space(messages)}
    if any(r.get("proposal") for m in out["messages"] for r in m.get("results") or []):
        out["proposals"] = {str(p["id"]): _card(p) for p in conn.execute(
            "SELECT * FROM nova_proposals WHERE thread_id=? AND user_id=? AND workspace=?",
            (row["id"], *scope)).fetchall()}
    if row["turn_id"]:
        turn = conn.execute("SELECT request_id,text FROM nova_turns WHERE id=?",
                            (row["turn_id"],)).fetchone()
        if turn:
            out["pending"] = dict(turn)
    return out


# ---- turns ------------------------------------------------------------------

def _turn(conn, scope, request_id):
    return conn.execute("SELECT * FROM nova_turns WHERE user_id=? AND workspace=? "
                        "AND request_id=?", (*scope, request_id)).fetchone()


def request_status(conn, user_id, request_id):
    """Where a request got to, for a browser that lost its response."""
    scope = (user_id, models.current_actor())
    turn = _turn(conn, scope, request_id)
    if turn and turn["status"] == "running" and _recover(conn, scope, turn):
        turn = _turn(conn, scope, request_id)
    if not turn:
        return {"status": "unknown"}
    steps = json.loads(turn["outcomes"])
    return {"status": turn["status"], "thread_id": turn["thread_id"],
            "error": turn["error"],
            "doing": next((s["text"] for s in steps if s["status"] == "running"), None),
            "finished": sum(s["status"] != "running" for s in steps)}


def _settle(conn, scope, row):
    """Close the thread's turn first if it was cut off."""
    if row["turn_id"]:
        turn = conn.execute("SELECT * FROM nova_turns WHERE id=?", (row["turn_id"],)).fetchone()
        if turn is None:
            conn.execute("UPDATE nova_threads SET turn_id=NULL WHERE id=? AND turn_id=?",
                         (row["id"], row["turn_id"]))
            conn.commit()
            return _thread(conn, scope, row["id"])
        if _recover(conn, scope, turn):
            return _thread(conn, scope, row["id"])
    return row


def _recover(conn, scope, turn) -> bool:
    """Close a turn whose lease ran out. True if this call closed it."""
    if turn["status"] != "running" or turn["beat"] > _now() - LEASE:
        return False
    outcomes = json.loads(turn["outcomes"])
    won = conn.execute("UPDATE nova_turns SET status=?,error=? WHERE id=? AND status='running' "
                       "AND beat=?", ("done" if outcomes else "failed",
                                      None if outcomes else "Nova was cut off before doing anything.",
                                      turn["id"], turn["beat"]))
    conn.commit()
    if not won.rowcount:
        return False
    if not outcomes:
        _release(conn, scope, turn["thread_id"], turn["id"])
        return True
    row = conn.execute("SELECT * FROM nova_threads WHERE id=? AND turn_id=?",
                       (turn["thread_id"], turn["id"])).fetchone()
    if row is None:         # finished and saved; only the turn's own status was left
        return True
    for o in outcomes:
        if o["status"] == "running":
            o.update(status="unknown", text=_what_happened(conn, scope, o))
    messages = json.loads(row["messages"])
    if turn["text"]:
        messages.append({"role": "user", "content": turn["text"]})
    messages.append(_reply({}, outcomes, "I was cut off before I could finish. "
                           "This is how far I got."))
    _save(conn, row["id"], turn["id"], messages)
    return True


def _what_happened(conn, scope, outcome):
    """Settle a step that was running when the turn was cut off."""
    if outcome.get("proposal"):
        p = _proposal(conn, scope, outcome["proposal"])
        action = json.loads(p["action"])
        conn.execute("UPDATE nova_proposals SET status='unknown' WHERE id=? AND status='running'",
                     (p["id"],))
        conn.commit()
        if action["type"] == "approve_and_send":
            ids = [i[0] for i in json.loads(p["detail"])["items"]]
            sent = conn.execute(
                "SELECT COUNT(*) FROM messages WHERE status IN ('sent','replied','bounced') "
                f"AND id IN ({','.join('?' for _ in ids)})", ids).fetchone()[0]
            return (f"Sending was cut off. {sent} of {len(ids)} emails are recorded as sent. "
                    "The rest were not sent; check the campaign before sending them.")
    return outcome["text"].rstrip("…") + ": I can't tell whether this finished. " \
        "Check it before asking again."


def _release(conn, scope, thread_id, turn_id):
    """Undo a claim that changed nothing. A chat created for it goes too."""
    if thread_id is None:
        return
    conn.execute("DELETE FROM nova_threads" + _WHERE + " AND turn_id=? AND messages='[]'",
                 (*scope, thread_id, turn_id))
    conn.execute("UPDATE nova_threads SET turn_id=NULL WHERE id=? AND turn_id=?",
                 (thread_id, turn_id))
    conn.commit()


def _save(conn, thread_id, turn_id, messages):
    done = conn.execute(
        "UPDATE nova_threads SET messages=?,updated=?,revision=revision+1,turn_id=NULL "
        "WHERE id=? AND turn_id=?",
        (json.dumps(messages), datetime.now(timezone.utc).isoformat(), thread_id, turn_id))
    conn.execute("UPDATE nova_turns SET status='done' WHERE id=? AND status='running'", (turn_id,))
    conn.commit()
    return done.rowcount == 1


def _beat(conn, turn_id, outcomes):
    """Record progress and prove this request still owns the turn."""
    kept = conn.execute("UPDATE nova_turns SET beat=?,outcomes=? WHERE id=? AND status='running'",
                        (_now(), json.dumps(outcomes), turn_id))
    conn.commit()
    if not kept.rowcount:
        raise _Lost()


def _post(conn, scope, thread_id, body):
    if body.get("workspace") != scope[1]:
        raise ApiError(409, "Workspace changed. Reload before continuing.", "workspace")
    request_id = api.opt_str(body, "request_id") or uuid.uuid4().hex
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", request_id):
        raise ApiError(400, "Invalid request id")
    decision = body.get("decision")
    raw_files = body.get("files")
    if decision is not None and raw_files is not None:
        raise ApiError(400, "Attachments can't be sent with a decision.")
    if decision is None:
        if raw_files is not None:
            text_val = body.get("text")
            if text_val is None:
                text_val = ""
            if not isinstance(text_val, str):
                raise ApiError(400, "'text' must be a string")
            cap = api.LIMITS["nova_text"]
            if len(text_val) > cap:
                raise ApiError(400, f"'text' exceeds {cap} characters")
            text = text_val.strip()
            if not text:
                text = "Analyze these files and work out my ideal customer."
            shown = api.memory_label(text) or text
        else:
            text = api.req_str(body, "text", max_key="nova_text")
            shown = api.memory_label(text) or text      # note contents stay out of history
    elif decision in ("approve", "cancel", "refresh") and thread_id \
            and type(body.get("proposal")) is int:
        text = shown = ""
    else:
        raise ApiError(400, "Invalid decision")

    turn = _turn(conn, scope, request_id)
    if turn and turn["status"] == "running" and _recover(conn, scope, turn):
        turn = _turn(conn, scope, request_id)
    if turn and turn["status"] == "running":
        raise ApiError(409, "Nova is still working on that message.", "in_progress")
    if turn and turn["status"] == "done":           # a retry of finished work
        return _view(conn, scope, _thread(conn, scope, turn["thread_id"]))

    prepared = None
    if raw_files is not None:
        try:
            prepared = filetext.prepare(raw_files)
        except filetext.FileTextError as e:
            raise ApiError(400, str(e)) from None

    row = None
    if thread_id is not None:
        row = _settle(conn, scope, _thread(conn, scope, thread_id))
        if row["turn_id"]:
            raise ApiError(409, "Nova is still working on another message in this chat.", "busy")
        # Tabs opened before revisions existed send only the message count.
        seen = body.get("revision")
        if (seen != row["revision"] if seen is not None
                else body.get("length") != len(json.loads(row["messages"]))):
            raise ApiError(409, "This chat changed in another tab.", "conflict")

    if turn:                                        # failed before acting: run it again
        started = conn.execute(
            "UPDATE nova_turns SET status='running',error=NULL,outcomes='[]',beat=?,thread_id=?,text=? "
            "WHERE id=? AND status='failed'", (_now(), thread_id, shown, turn["id"]))
        turn_id = turn["id"]
    else:
        started = conn.execute(
            "INSERT INTO nova_turns(user_id,workspace,request_id,thread_id,status,text,outcomes,beat) "
            "VALUES(?,?,?,?,'running',?,'[]',?) ON CONFLICT(user_id,workspace,request_id) DO NOTHING",
            (*scope, request_id, thread_id, shown, _now()))
        turn_id = started.lastrowid
    conn.commit()
    if not started.rowcount:
        raise ApiError(409, "Nova is still working on that message.", "in_progress")
    if row is not None:
        claimed = conn.execute(
            "UPDATE nova_threads SET turn_id=? WHERE id=? AND revision=? AND turn_id IS NULL",
            (turn_id, thread_id, row["revision"]))
        conn.commit()
        if not claimed.rowcount:
            conn.execute("DELETE FROM nova_turns WHERE id=?", (turn_id,))
            conn.commit()
            raise ApiError(409, "This chat changed in another tab.", "conflict")
    else:
        thread_id = conn.execute(
            "INSERT INTO nova_threads(user_id,workspace,title,messages,updated,turn_id) "
            "VALUES(?,?,?,'[]',?,?)", (*scope, " ".join(shown.split())[:72],
                                       datetime.now(timezone.utc).isoformat(), turn_id)).lastrowid
        conn.execute("UPDATE nova_turns SET thread_id=? WHERE id=?", (thread_id, turn_id))
        # Old request ids are only useful for retries.
        conn.execute("DELETE FROM nova_turns WHERE user_id=? AND status<>'running' AND beat<?",
                     (scope[0], _now() - 7 * 86400))
        conn.commit()

    outcomes = []
    try:
        messages = json.loads(row["messages"]) if row else []
        extra = _take_turn(conn, scope, thread_id, turn_id, messages, text, shown,
                           body, outcomes, files=prepared)
    except _Lost:
        raise ApiError(409, "This took too long and was closed. Reopen the chat to see "
                            "what was done.", "conflict")
    except Exception as e:
        if outcomes:        # work happened: keep the turn so it is reported, not repeated
            print(f"[nova] turn {turn_id} failed after acting: {e!r}", flush=True)
            messages = json.loads(row["messages"]) if row else []
            if shown:
                messages.append({"role": "user", "content": shown})
            for o in outcomes:
                if o["status"] == "running":
                    o.update(status="unknown", text=_what_happened(conn, scope, o))
            messages.append(_reply({}, outcomes, "Something went wrong part way. "
                                   "This is how far I got."))
            _save(conn, thread_id, turn_id, messages)
            return _view(conn, scope, _thread(conn, scope, thread_id))
        message = e.message if isinstance(e, ApiError) else "Something went wrong."
        conn.execute("UPDATE nova_turns SET status='failed',error=? WHERE id=? AND status='running'",
                     (message, turn_id))
        conn.commit()
        _release(conn, scope, thread_id, turn_id)
        raise
    out = _view(conn, scope, _thread(conn, scope, thread_id))
    if extra:               # shown once, never stored in the chat
        out["messages"][-1]["content"] += extra
    return out


def _take_turn(conn, scope, thread_id, turn_id, messages, text, shown, body, outcomes,
               files=None):
    """Answer one claimed request and save it. Returns text to show only now."""
    from . import assistant, drafter
    began = time.monotonic()
    client_tz = api.opt_str(body, "client_timezone")
    if client_tz and not timezones.is_valid_zone(client_tz):
        client_tz = None
    run = lambda actions: _execute(conn, scope, thread_id, turn_id, actions, client_tz, outcomes)
    extra = ""

    if body.get("decision"):
        lead = _decide(conn, scope, thread_id, turn_id, body, client_tz, outcomes)
        messages.append(_reply({}, outcomes, lead))
        if body["decision"] == "cancel":
            messages[-1]["settled"] = True      # the card already says so
    else:
        if files is not None:
            if not drafter.is_enabled(conn):
                raise ApiError(400, "add your AI key in AI setup to chat with the assistant")
            names = list(files.get("names") or [])
            messages.append({"role": "user", "content": shown, "files": names})
            with drafter.time_budget(TURN_BUDGET):
                try:
                    result = assistant.read_files(
                        conn, messages, files.get("text") or "",
                        files.get("images") or [], names,
                        files.get("skipped") or [])
                except drafter.DraftError as e:
                    print(f"[nova] model call failed: "
                          f"{type(e.__cause__ or e).__name__}", flush=True)
                    raise api.assistant_model_error(e)
                msg = _reply(result, {}, nav=[])
                if result.get("icp"):
                    msg["icp"] = result["icp"]
                    msg["actions"] = [{"type": "navigate", "href": "#/prospect",
                                       "label": "Find prospects like this"}]
                messages.append(msg)
                spent = time.monotonic() - began
                with drafter.time_budget(max(0, TURN_BUDGET - spent)
                                         if spent < TURN_BUDGET - COMPACT_RESERVE else 0):
                    messages = assistant.compact(conn, messages)
        else:
            memory = api.assistant_memory(conn, scope[0], "GET", {})
            command = api._memory_command(conn, scope[0], text, memory, messages)
            reply = command[1] if command else api._profile_command(conn, text)
            messages.append({"role": "user", "content": shown})
            nav, result = [], {"reply": reply}
            with drafter.time_budget(TURN_BUDGET):
                if not reply:
                    _, result = api.assistant_chat(conn, {}, {
                        "messages": messages, "open_campaign_id": body.get("open_campaign_id")},
                        memory=memory["notes"])
                    nav = run(result.get("actions") or [])
                messages.append(_reply(result, outcomes, nav=nav))
                if command and command[2]:
                    messages[-1]["memory_revision"] = memory["revision"]
                    lines = [f"{i}. {n}" for i, n in enumerate(memory["notes"], 1)]
                    extra = ("\n" + "\n".join(lines) + "\nSay “edit memory 1 to …” or “forget memory 1”."
                             if lines else "\nNothing saved yet. Say “Remember that …” to add a note.")
                # Fold a long chat's older turns into a summary. Without enough time
                # left for the model, compact() writes a plain digest itself.
                spent = time.monotonic() - began
                with drafter.time_budget(max(0, TURN_BUDGET - spent)
                                         if spent < TURN_BUDGET - COMPACT_RESERVE else 0):
                    messages = assistant.compact(conn, messages)
    messages[-1]["secs"] = max(1, round(time.monotonic() - began))
    if not _save(conn, thread_id, turn_id, messages):
        raise _Lost()
    return extra


# Words that claim finished work. Without a result behind them they are wrong.
_CLAIM = re.compile(
    r"\b(?:I|I['’]ve|I have|we['’]ve)\s+(?:just |now |already |successfully )*"
    r"(?:created|added|deleted|removed|renamed|updated|changed|drafted|generated|sent|approved|"
    r"activated|paused|suppressed|configured|set)\b|"
    r"\b(?:has|have) been (?:created|added|deleted|removed|updated|drafted|sent|approved|activated)\b|"
    r"^\s*(?:done|all set|all done)\b", re.I)


def _reply(result, outcomes, lead=None, nav=()):
    """Nova's message for this turn. The model wrote its prose before anything
    ran, so only the recorded outcomes describe what was done."""
    notes = [lead] if lead else []
    if result.get("setup_note"):
        notes.append(result["setup_note"])
    if result.get("dropped"):
        parts = " and ".join(dict.fromkeys(result.get("missed") or ["part of it"]))
        notes.append(f"I couldn't do one part: {parts}. What would you like for that?")
    said = result.get("reply") or "…"
    acted = bool(outcomes or notes)
    if acted and not lead:
        # A question the model asked must not vanish with its prose.
        question = re.search(r"[^.!?\n]+\?\s*$", said)
        if question and not result.get("setup_note") and not result.get("dropped"):
            notes.append(question[0].strip())
    elif not acted:
        notes = [said]
        if "persona" in result and _CLAIM.search(said):     # a model wrote this
            notes.append("(Nothing was changed by this message.)")
    lines = [o["text"] for o in outcomes]
    lines = ([lead] + lines if lead else lines + notes) if acted else notes
    message = {"role": "assistant",
               "content": lines[0] if len(lines) == 1 else
               "\n".join(lines) if not acted else "\n".join("• " + n for n in lines),
               "intent": None if acted else result.get("intent"),
               "steps": [] if acted else result.get("steps") or [],
               "actions": list(nav)}
    if outcomes:
        message["results"] = outcomes
        message["lead"] = "\n".join(notes)
    if result.get("choices") and not acted:
        message["choices"] = result["choices"]
    if any(_campaign_types(o["type"]) or o["type"] == "edit_contact" for o in outcomes):
        message["campaign_changed"] = True
    return message


# ---- actions ----------------------------------------------------------------

_DOING = {"create_list": "Creating the list {name}", "add_to_list": "Adding contacts to {list_name}",
          "create_campaign": "Creating the campaign {name}", "generate_drafts": "Drafting emails",
          "verify_domain": "Checking DNS for {domain}", "create_first_step": "Writing step 1",
          "add_followup": "Adding a follow-up", "delete_list": "Deleting the list {list_name}",
          "delete_campaign": "Deleting the campaign {campaign_name}",
          "remove_from_campaign": "Removing {contact_name} from {campaign_name}",
          "delete_contact": "Deleting {contact_name}", "approve_and_send": "Sending emails",
          "set_campaign_status": "Changing the campaign's status"}


def _doing(a):
    text = _DOING.get(a["type"], a["type"].replace("_", " ").capitalize())
    return re.sub(r"\{(\w+)\}", lambda m: f"“{a.get(m[1]) or ''}”", text) + "…"


def _bind(a, made):
    """Point an action at what this turn actually created, never at an older
    list or campaign that happens to share the name."""
    a = dict(a)
    for kind in ("list", "campaign"):
        name = str(a.get(kind + "_name") or "").strip().lower()
        if a.get(kind + "_id") is None and (kind, name) in made:
            a[kind + "_id"] = made[(kind, name)]
    return a


def _needs(a):
    """The lists and campaigns an action relies on."""
    return {(k, a.get(k + "_id") or str(a.get(k + "_name") or "").strip().lower())
            for k in ("list", "campaign") if a.get(k + "_id") or a.get(k + "_name")}


def _relies_on_setup(a):
    """Steps that would act on a wrong audience or text if setup went wrong."""
    return a["type"] in ("generate_drafts", "approve_and_send") or a.get("status") == "active"


def _execute(conn, scope, thread_id, turn_id, actions, client_tz, outcomes):
    """Run the turn's actions in order. Returns navigation links for the UI.
    A step whose list or campaign had a problem earlier in the turn is skipped,
    so drafts never go to a half-built audience."""
    from . import assistant
    nav, made, broken = [], {}, {}
    for a in actions:
        t = a.get("type")
        if t in assistant.NAV_TYPES:
            nav.append(a)
            continue
        a = _bind(a, made)
        blocked = next((broken[n][0] for n in _needs(a) if n in broken
                        and (broken[n][1] or _relies_on_setup(a))), None)
        if blocked:
            outcomes.append({"type": t, "status": "skipped",
                             "text": f"Skipped “{_doing(a).rstrip('…')}” because an earlier "
                                     f"step didn't finish: {blocked}"})
            continue
        outcomes.append({"type": t, "status": "running", "text": _doing(a)})
        _beat(conn, turn_id, outcomes)
        try:
            if _needs_approval(conn, a):
                done = _propose(conn, scope, thread_id, a, client_tz)
            else:
                done = api._run_nova_action(conn, a, client_tz)
        except Exception as e:      # one bad step must not sink the whole turn
            done = _failed(e)
        outcomes[-1] = o = _outcome(a, done)
        if t in ("create_list", "create_campaign"):
            kind = t[7:]
            name = a["name"].strip().lower()
            if o.get(kind + "_id"):
                made[(kind, name)] = o[kind + "_id"]
            else:
                broken[(kind, name)] = (o["text"], True)
        elif o["status"] == "failed" and t != "edit_draft":
            for n in _needs(a):
                broken.setdefault(n, (o["text"], False))
    if outcomes:
        _beat(conn, turn_id, outcomes)
    return nav


def _failed(e):
    if isinstance(e, ApiError):
        return {"status": "failed", "text": e.message if e.status == 409 else
                f"Couldn't complete that step: {e.message}"}
    if isinstance(e, ValueError):       # the data layer's own refusals
        return {"status": "failed", "text": f"Couldn't complete that step: {e}"}
    print(f"[nova] action failed: {e!r}", flush=True)
    return {"status": "failed", "text": "Couldn't complete that step because something "
                                        "went wrong. Nothing more was done for it."}


def _outcome(a, done):
    """What the UI and the history keep about one step, with one link to it."""
    o = dict(done) if isinstance(done, dict) else {"text": done or "Done."}
    o = dict({"type": a["type"], "status": "done"}, **o)
    if o["status"] == "done" and not o.get("href"):
        t, cid, lid = a["type"], a.get("campaign_id") or o.get("campaign_id"), \
            a.get("list_id") or o.get("list_id")
        if t.startswith("delete_"):
            pass
        elif t == "edit_draft":
            o.update(href="#/review", link="Open Review")
        elif _campaign_types(t) and cid and t != "show_drafts":
            o.update(href=f"#/campaign/{cid}", link="Open campaign")
        elif t.endswith("_list") and lid:
            o.update(href=f"#/contacts?list_id={lid}", link="Open list")
        elif t.endswith("_domain"):
            o.update(href="#/domain", link="Sending domains")
    return o


# ---- proposals --------------------------------------------------------------

def _waiting(conn, campaign_id):
    """Approved mail, follow-ups included, that activating the campaign would let out."""
    followups = models.approved_followups_owed(conn, models.get_campaign(conn, campaign_id))
    return [["followup", *f] for f in followups] + [list(r) for r in conn.execute(
        "SELECT m.id,m.revision,m.approved_recipient FROM messages m WHERE m.campaign_id=? "
        "AND m.status IN ('approved','scheduled') ORDER BY m.id", (campaign_id,)).fetchall()]


def _needs_approval(conn, a) -> bool:
    from . import assistant
    if a["type"] in assistant.CONFIRM_TYPES:
        return True
    if a["type"] == "set_campaign_status" and a["status"] == "active":
        camp = api._resolve_campaign(conn, a)
        return bool(camp and camp["status"] != "active" and _waiting(conn, camp["id"]))
    return False


def _plural(n, word):
    return f"{n} {word}{'' if n == 1 else 's'}"


def _quiet(camp, zone=None):
    """The quiet-hours part of a card's sentence; equal times mean none."""
    if camp["quiet_start"] == camp["quiet_end"]:
        return ""
    start, end = scheduler.clock12(camp["quiet_start"]), scheduler.clock12(camp["quiet_end"])
    return f", outside quiet hours {start} – {end} ({zone or camp['timezone']})"


def _describe(conn, a, client_tz=None):
    """The exact scope of an action, read from the database. ``bound`` must be
    the same when it is approved, or the approval was for something else."""
    t = a["type"]
    if t == "delete_list":
        row = models.get_contact_list(conn, a["list_id"])
        if not row:
            raise ApiError(404, "That list no longer exists.")
        n = len(models.contact_ids_in_list(conn, row["id"]))
        return {"action": {"type": t, "list_id": row["id"], "list_name": row["name"]},
                "target": f"list:{row['id']}", "title": f"Delete the list “{row['name']}”?",
                "lines": [f"The list has {_plural(n, 'contact')}. The contacts stay in your workspace.",
                          "This can't be undone."],
                "confirm": "Delete list", "bound": [row["id"], row["name"], n]}
    if t == "delete_contact":
        row = models.get_contact(conn, a["contact_id"])
        if not row:
            raise ApiError(404, "That contact no longer exists.")
        name = f"{row.get('first_name') or ''} {row.get('last_name') or ''}".strip() \
            or row.get("email") or "this contact"
        n = conn.execute("SELECT COUNT(*) FROM messages WHERE contact_id=?",
                         (row["id"],)).fetchone()[0]
        return {"action": {"type": t, "contact_id": row["id"], "contact_name": name},
                "target": f"contact:{row['id']}", "title": f"Delete {name}?",
                "lines": [row.get("email") or "No email address",
                          f"{_plural(n, 'email')} and drafts to this person go too. "
                          "This can't be undone."],
                "confirm": "Delete contact", "bound": [row["id"], name, row.get("email"), n]}
    if t == "suppress_address":
        email = a["email"]
        return {"action": {"type": t, "email": email}, "target": f"email:{email}",
                "title": f"Never email {email}?",
                "lines": ["The address goes on your do-not-email list. "
                          "You can remove it later under Suppressions."],
                "confirm": "Add to list", "bound": [email]}

    camp = api._resolve_campaign(conn, a)
    if not camp:
        raise ApiError(404, "That campaign no longer exists.")
    cid, name = camp["id"], camp["name"]
    action = {"type": t, "campaign_id": cid, "campaign_name": name}
    sender = f"{camp.get('from_name') or ''} <{camp.get('from_email') or 'no sender set'}>".strip()
    out = {"action": action, "target": f"campaign:{cid}:{t}"}
    if t == "delete_campaign":
        counts = {r[0]: r[1] for r in conn.execute(
            "SELECT status,COUNT(*) FROM messages WHERE campaign_id=? GROUP BY status",
            (cid,)).fetchall()}
        unsent = sum(counts.get(s, 0) for s in ("pending_approval", "approved", "scheduled"))
        total = sum(counts.values())
        return dict(out, title=f"Delete the campaign “{name}”?", confirm="Delete campaign",
                    lines=[f"Status: {camp['status']}. Its steps, {_plural(unsent, 'unsent draft')} "
                           f"and {_plural(total - unsent, 'past email')} are deleted.",
                           "This can't be undone."],
                    bound=[cid, name, camp["status"], unsent, total])
    if t == "set_campaign_status":
        waiting = _waiting(conn, cid)
        zone = client_tz if client_tz and camp["timezone"] == "UTC" else camp["timezone"]
        action["status"] = "active"
        digest = hashlib.sha256(json.dumps(waiting).encode()).hexdigest()
        return dict(out, title=f"Activate “{name}”?", confirm="Activate",
                    lines=[f"{_plural(len(waiting), 'approved email')} will start sending from "
                           f"{sender}, up to {camp['daily_limit']} a day{_quiet(camp, zone)}."],
                    bound=[cid, name, sender, zone, camp["daily_limit"], camp["quiet_start"],
                           camp["quiet_end"], digest])
    # approve_and_send
    api._resolve_live_send_fn(conn, camp.get("from_email"))     # refuse early: no sender
    emails, domains = models.suppression_sets(conn, camp["owner_email"])
    rows = conn.execute(
        "SELECT m.id,m.revision,LOWER(TRIM(ct.email)) AS email FROM messages m "
        "JOIN contacts ct ON ct.id=m.contact_id WHERE m.campaign_id=? "
        "AND m.status='pending_approval' ORDER BY m.id", (cid,)).fetchall()
    items = [[r["id"], r["revision"], r["email"]] for r in rows
             if not scheduler.is_suppressed(r["email"], emails, domains)]
    if not items:
        raise ApiError(409, f"“{name}” has no pending drafts to send — draft some first.")
    left = len(rows) - len(items)
    lines = [f"From {sender}. Up to {camp['daily_limit']} a day{_quiet(camp)}."]
    if left:
        lines.append(f"{_plural(left, 'draft')} left out: no address, or on your do-not-email list.")
    if len(items) > SEND_MAX:
        lines.append(f"This covers the first {SEND_MAX} of {len(items)}. Ask again for the rest.")
        items = items[:SEND_MAX]
    return dict(out, title=f"Send {_plural(len(items), 'email')} for “{name}”?", lines=lines,
                confirm="Approve and send", items=items, bound=[cid, name, sender])


def _propose(conn, scope, thread_id, a, client_tz):
    detail = _describe(conn, a, client_tz)
    action = detail.pop("action")
    target = detail.pop("target")
    detail["tz"] = client_tz
    conn.execute("UPDATE nova_proposals SET status='replaced' WHERE thread_id=? AND target=? "
                 "AND status='pending'", (thread_id, target))
    pid = conn.execute(
        "INSERT INTO nova_proposals(user_id,workspace,thread_id,target,action,detail,status,expires) "
        "VALUES(?,?,?,?,?,?,'pending',?)",
        (*scope, thread_id, target, json.dumps(action), json.dumps(detail),
         _now() + PROPOSAL_TTL)).lastrowid
    conn.commit()
    return {"status": "waiting", "proposal": pid, "text":
            f"{detail['title']} This waits for the member's decision on the card."}


def _proposal(conn, scope, proposal_id):
    row = conn.execute("SELECT * FROM nova_proposals" + _WHERE, (*scope, proposal_id)).fetchone()
    if not row:
        raise ApiError(404, "That request no longer exists.")
    return row


def _card(p):
    """The client's view of a proposal."""
    detail = json.loads(p["detail"])
    expired = p["status"] == "pending" and p["expires"] <= _now()
    return {"id": p["id"], "type": json.loads(p["action"])["type"], "title": detail["title"],
            "lines": detail["lines"], "confirm": detail["confirm"],
            "count": len(detail.get("items") or []),
            "status": "expired" if expired else p["status"]}


def proposal_review(conn, user_id, proposal_id):
    """The exact emails a send proposal covers. A draft that changed since is
    listed as changed and can't be approved from here."""
    p = _proposal(conn, (user_id, models.current_actor()), proposal_id)
    out, detail = _card(p), json.loads(p["detail"])
    if out["type"] != "approve_and_send":
        raise ApiError(400, "There are no emails to review for this request.")
    now = {m["id"]: m for m in models.list_messages(
        conn, campaign_id=json.loads(p["action"])["campaign_id"], limit=100000)}
    out["items"], out["changed"] = [], 0
    for mid, revision, recipient in detail["items"]:
        m = now.get(mid)
        if not m or m["revision"] != revision or m["status"] != "pending_approval" \
                or (m.get("email") or "").strip().lower() != recipient:
            out["changed"] += 1
            continue
        out["items"].append({
            "id": mid, "revision": revision, "recipient": recipient,
            "contact_id": m["contact_id"], "campaign_id": m["campaign_id"],
            "name": f"{m.get('first_name') or ''} {m.get('last_name') or ''}".strip(),
            "subject": m["subject"], "body": m["body"]})
    return out


def _decide(conn, scope, thread_id, turn_id, body, client_tz, outcomes):
    """Act on the member's decision about one card. Returns the lead sentence."""
    p = _proposal(conn, scope, body["proposal"])
    if p["thread_id"] != thread_id:
        raise ApiError(404, "That request no longer exists.")
    action, detail = json.loads(p["action"]), json.loads(p["detail"])
    title = detail["title"].rstrip("?")
    if body["decision"] == "cancel":
        if not _move(conn, p, "pending", "cancelled"):
            raise ApiError(409, "That request was already decided.", "conflict")
        return f"Cancelled: {title}. Nothing was changed."

    def ask_again(why, status):
        _move(conn, p, "pending", status)
        outcomes.append({"type": action["type"], "status": "running", "text": _doing(action)})
        try:
            done = _propose(conn, scope, thread_id, action, detail.get("tz") or client_tz)
        except Exception as e:
            done = _failed(e)
        outcomes[-1] = _outcome(action, done)
        return why

    if body["decision"] == "refresh":
        if p["status"] not in ("pending", "expired", "stale", "unknown", "cancelled", "failed"):
            raise ApiError(409, "That request was already decided.", "conflict")
        return ask_again("Here is the current state.", "replaced")
    if p["status"] != "pending":
        raise ApiError(409, "That request was already decided.", "conflict")
    if p["expires"] <= _now():
        return ask_again("That request expired, so nothing was done. "
                         "Here is a current one to check.", "expired")
    try:
        current = _describe(conn, action, detail.get("tz"))
    except ApiError as e:
        if e.status == 404:
            _move(conn, p, "pending", "stale")
        raise ApiError(409, e.message + " Nothing was done.", "proposal")
    if current["bound"] != detail["bound"]:
        return ask_again("Something changed since you saw that request, so nothing was done. "
                         "Check the updated one.", "stale")
    chosen = _chosen(body, detail) if action["type"] == "approve_and_send" else None
    outcomes.append({"type": action["type"], "status": "running", "text": _doing(action),
                     "proposal": p["id"]})
    _beat(conn, turn_id, outcomes)
    if not _move(conn, p, "pending", "running"):
        outcomes.clear()
        raise ApiError(409, "That request was already decided.", "conflict")
    try:
        if chosen is not None:
            done = _send(conn, action, chosen)
        else:
            done = api._run_nova_action(conn, action, detail.get("tz"))
    except Exception as e:
        done = _failed(e)
    # The finished step replaces the card reference: the card is settled now.
    outcomes[-1] = o = _outcome(action, done)
    _move(conn, p, "running", {"done": "done", "stale": "stale"}.get(o["status"], "failed")
          if o["status"] != "held" else "done")
    if o["status"] == "stale":
        o["status"] = "failed"
        return "Those drafts changed since you reviewed them, so nothing was sent. " \
               "Ask me again to review the new versions."
    return ""       # the result speaks for itself


def _move(conn, p, old, new):
    done = conn.execute("UPDATE nova_proposals SET status=? WHERE id=? AND status=?",
                        (new, p["id"], old))
    conn.commit()
    return done.rowcount == 1


def _chosen(body, detail):
    """The reviewed emails: a non-empty subset of exactly what was proposed."""
    items = body.get("items")
    if not isinstance(items, list) or not items:
        raise ApiError(400, "Review the emails and choose at least one to send.")
    offered = {i[0]: i for i in detail["items"]}
    chosen = []
    for it in items:
        known = offered.get(it.get("id")) if isinstance(it, dict) \
            and type(it.get("id")) is int else None
        if not known or [it["id"], it.get("revision"), it.get("recipient")] != known:
            raise ApiError(409, "Those emails don't match the ones shown. Review them again.",
                           "proposal")
        chosen.append({"id": known[0], "expected_revision": known[1],
                       "expected_recipient": known[2]})
    return chosen


_HELD = {"quiet_hours": "it is quiet hours", "daily_limit_reached": "today's limit is reached",
         "rate_capped": "they go out in batches", "suppressed": "on your do-not-email list",
         "send_error": "sending failed, and the reason is on each contact in the campaign",
         "send_failed": "sending was stopped after a problem, and the campaign shows what to do",
         "recipient_changed": "the address changed", "stale_state": "the draft or campaign changed",
         "replies_unchecked": "waiting for a reply check"}


def _send(conn, action, chosen):
    cid, name = action["campaign_id"], action["campaign_name"]
    _, r = api.campaign_approve_send(conn, {}, {"live": True, "items": chosen}, cid,
                                     max_send=config.WORKER_BATCH or None)
    sent, held, changed = r["sent"], r["held"], len(r["held_review"])
    if not r["approved"]:
        return {"status": "stale", "text": f"No email was sent for “{name}”."}
    parts = [f"Sent {_plural(sent, 'email')} for “{name}”."]
    if changed:
        parts.append(f"{changed} not approved because the draft or address changed.")
    for reason, n in held.items():
        parts.append(f"{n} not sent: {_HELD.get(reason, reason.replace('_', ' '))}.")
    if any(held.get(k) for k in ("quiet_hours", "daily_limit_reached", "rate_capped", "send_error")):
        active = (models.get_campaign(conn, cid) or {}).get("status") == "active"
        parts.append("Approved emails that are waiting go out automatically."
                     if active else "The ones waiting go out once the campaign is active.")
    return {"status": "done" if sent and not held and not changed else "held",
            "title": f"{sent} of {len(chosen)} sent", "about": name, "text": " ".join(parts),
            "href": f"#/campaign/{cid}", "link": "Open campaign"}
