"""Scheduled-sending worker.

Runs the dispatch pass across ACTIVE campaigns so approved, due messages go
out automatically — follow-ups drip at their scheduled time without a human
clicking send. Each campaign is processed by models.run_send_simulation,
which already enforces every safeguard (approval evidence, recipient binding,
suppression, daily limit, quiet hours, and scheduled_at due-time). In live
mode it sends over SMTP/API; otherwise it is the labeled simulation.

When polling is on, each pass FIRST checks connected reply sources (Resend
receiving domains and verified IMAP mailboxes) so a reply stops its follow-ups
before they can go out. If an owner's reply check fails, that owner's
follow-ups are held ('replies_unchecked') while first emails still go out;
after sending it forwards copies of new human replies to their forward_to
addresses. Only campaigns with status 'active' are processed, so drafting or
pausing a campaign stops the worker from touching it.

Two ways to run:
  * One pass — for a cron / serverless scheduler (e.g. Vercel Cron):
        python3 -m outreach.worker --once
    or POST /api/worker/run (token-gated; see server.py).
  * Continuous loop — for a persistent host / VPS:
        python3 -m outreach.worker --loop [--interval SECONDS]
"""
from __future__ import annotations

import json
import sys
import time

from . import config, mailer, models
from . import db as dbmod


def _provider_sender_for(conn, owner: str,
                         from_email: str | None = None) -> "tuple[object, str] | None":
    """If the owner has a sending domain connected to an email provider
    (Resend/Postmark) that the provider reports verified, build a send function
    that posts through that provider's API. Sends leave from the domain's
    configured From address (or a campaign override on the same domain). With
    several connected domains, the one matching ``from_email`` is used."""
    if not owner:
        return None
    from . import providers, secrets
    rows = conn.execute(
        "SELECT * FROM sending_domains WHERE (owner_email=? OR owner_email IS NULL) "
        "AND provider IS NOT NULL AND provider_status='verified' "
        "AND from_email IS NOT NULL AND from_email!='' ORDER BY id",
        (owner,)).fetchall()
    if not rows:
        return None
    wanted = (from_email or "").strip().lower().rpartition("@")[2]
    d = dict(next((r for r in rows if (r["domain"] or "").lower() == wanted), rows[0]))
    provider = d.get("provider")
    if not providers.is_api_provider(provider or ""):
        return None
    raw = secrets.get(conn, d.get("provider_secret_ref") or "")
    if not raw:
        return None
    try:
        creds = json.loads(raw)
    except ValueError:
        return None
    dom_from, dom_name = d.get("from_email"), d.get("from_name")
    reply_domain = (d.get("reply_domain") or "").strip()
    reply_on = ((d.get("reply_status") or "").strip().lower() == "verified"
                and bool(reply_domain))

    def send_fn(to_email, subject, body_text, from_email=None, from_name=None,
                message_id=None, _p=provider, _c=creds, _fe=dom_from,
                _fn=dom_name, _rd=reply_domain if reply_on else None):
        kwargs = {}
        if _rd and message_id is not None:
            from . import msgid
            kwargs["reply_to"] = msgid.reply_address(message_id, _rd)
        providers.send(_p, _c, (from_email or _fe), (from_name or _fn),
                       to_email, subject, body_text, message_id=message_id,
                       **kwargs)
    return send_fn, f"{provider} {dom_from}"


def _sender_for(conn, campaign) -> tuple[object, str]:
    """Pick the send function + a human label for one campaign.

    Preference order: a verified provider-connected domain (send from the
    domain via the provider API); then the campaign owner's own verified SMTP
    mailbox; then the env main mailbox when env live sending is enabled.
    Otherwise None → the labeled simulation (nothing on the wire)."""
    from . import mailboxes
    owner = campaign.get("owner_email")
    prov = _provider_sender_for(conn, owner, campaign.get("from_email"))
    if prov is not None:
        return prov
    mb = mailboxes.default_sender(conn, owner) if owner else None
    if mb is not None:
        st = mailboxes.smtp_settings(conn, owner, mb["id"])

        def send_fn(to_email, subject, body_text, from_email=None,
                    from_name=None, message_id=None, _st=st):
            mailer.send(to_email, subject, body_text, from_email=from_email,
                        from_name=from_name, message_id=message_id, settings=_st)
        return send_fn, f"mailbox {mb['from_email']}"
    if mailer.is_live():
        return mailer.send, "env mailbox"
    return None, "simulation"


def _inbox_counts(summary: dict | None) -> dict:
    summary = summary or {}
    return {k: int(summary.get(k, 0) or 0)
            for k in ("mailboxes", "replies", "bounces", "review", "errors")}


def _poll_replies(conn) -> dict:
    """Check every connected reply source once (Resend receiving domains and
    verified IMAP mailboxes). Returns the inbox summary counts."""
    from . import replies
    summary, _ = replies.check_all(conn)
    return _inbox_counts(summary)


def _note_problem(conn, campaign, text) -> None:
    try:
        models.set_send_problem(conn, campaign, text)
    except Exception as e:  # reporting must never sink the pass
        print(f"[worker] note error c{campaign['id']}: {e!r}", flush=True)


def _owner_key(value) -> str:
    return (value or "").strip().lower()


def run_once(conn, live: bool | None = None, poll: bool = True) -> dict:
    """One autonomous pass: check reply sources FIRST (when poll is on), then
    draft due follow-ups, send every active campaign's due, approved messages
    from its owner's verified mailbox/provider domain (env/simulation
    fallback), then forward copies of new human replies to members. Every
    safeguard still runs in run_send_simulation; only fully-approved, due
    messages are sent. If a reply check fails, follow-ups for that owner are
    held ('replies_unchecked') and first emails still go out.

    ``live`` forces the env-mailbox branch on/off for campaigns without an
    owner mailbox (default: whatever env live sending is set to)."""
    from . import replies
    campaigns = [c for c in models.list_campaigns(conn)
                 if c.get("status") == "active"]
    failed_owners: set = set()
    inbox_summary: dict | None = None
    if poll:
        try:
            summary, failed_owners = replies.check_all(conn)
            inbox_summary = _inbox_counts(summary)
        except Exception as e:  # checking must never sink the sending pass
            print(f"[worker] reply check error: {e!r}", flush=True)
            inbox_summary = {"mailboxes": 0, "replies": 0, "bounces": 0,
                             "review": 0, "errors": 1}
            try:
                failed_owners = replies.connected_owners(conn)
            except Exception:
                failed_owners = set()
    failed_all = any(o is None for o in failed_owners)
    failed_keys = {_owner_key(o) for o in failed_owners
                   if o is not None and _owner_key(o)}
    sent = 0
    held: dict[str, int] = {}
    per = []
    completed: list[dict] = []
    errors = 0
    any_live = False
    # Bulk-sending pacing, enforced per SENDER ACCOUNT (campaign owner), since
    # each member sends from their own default mailbox:
    #   * WORKER_BATCH caps how many this account sends in THIS pass (drip), and
    #   * SENDER_DAILY_CAP caps its total for the whole day across campaigns.
    # 0 disables either. The per-campaign daily_limit still applies underneath.
    batch = config.WORKER_BATCH
    day_cap = config.SENDER_DAILY_CAP
    sent_today = models.sent_today_by_owner(conn) if day_cap else {}
    batch_left: dict[str, int] = {}
    day_left: dict[str, int] = {}
    # Autonomous follow-ups: after the reply check, draft any sequence steps
    # that have come due (prior step sent wait_days ago, no reply/bounce).
    # These land in pending_approval — the approval gate still governs send.
    followups = 0
    for c in campaigns:
        if (c.get("step_count") or 0) > 1:
            try:
                followups += models.generate_due_followups(conn, c["id"])["created"]
            except Exception as e:  # never let follow-up drafting sink a pass
                print(f"[worker] followup error c{c['id']}: {e}", flush=True)
    for c in campaigns:
        owner = c.get("owner_email") or ""
        caps = []
        if batch:
            batch_left.setdefault(owner, batch)
            caps.append(batch_left[owner])
        if day_cap:
            day_left.setdefault(owner, max(0, day_cap - sent_today.get(owner, 0)))
            caps.append(day_left[owner])
        max_send = min(caps) if caps else None
        hold_followups = failed_all or _owner_key(owner) in failed_keys
        # One campaign's problem (say, a mailbox password that no longer
        # decrypts) must not stop everyone else's sending.
        try:
            send_fn, label = _sender_for(conn, c)
            if live is not None:
                # Explicit override still prefers the owner mailbox when present.
                if send_fn is None and live:
                    send_fn, label = mailer.send, "env mailbox"
                elif not live:
                    send_fn, label = None, "simulation"
            if send_fn is None and live is None and config.PUBLIC:
                # Hosted, with nothing able to send: hold the mail. Simulating
                # here would record real approved emails as sent when nobody
                # received them.
                held["no_sender"] = held.get("no_sender", 0) + 1
                _note_problem(conn, c, "No connected mailbox or domain can send from "
                                       f"{c.get('from_email') or 'this campaign'}.")
                per.append({"campaign_id": c["id"], "name": c.get("name"),
                            "sent": 0, "via": "no sender connected"})
                continue
            if send_fn is not None:
                any_live = True
            r = models.run_send_simulation(
                conn, c["id"], send_fn=send_fn, max_send=max_send,
                hold_followups=hold_followups)
        except Exception as e:
            errors += 1
            print(f"[worker] send error c{c['id']}: {e!r}", flush=True)
            per.append({"campaign_id": c["id"], "name": c.get("name"),
                        "sent": 0, "error": str(e)[:200]})
            _note_problem(conn, c, "Your sending account couldn’t be used. "
                                   "Check its connection and password.")
            continue
        _note_problem(conn, c, None)
        sent += r["sent"]
        if batch:
            batch_left[owner] -= r["sent"]
        if day_cap:
            day_left[owner] -= r["sent"]
        for k, v in r["held"].items():
            held[k] = held.get(k, 0) + v
        entry = {"campaign_id": c["id"], "name": c.get("name"),
                 "sent": r["sent"], "via": label}
        # An active campaign that has sent everything and has nothing left in
        # flight (and no follow-ups still owed) is finished: mark it 'completed'
        # so the worker stops re-scanning it every pass. Guarded so a transient
        # error here never sinks the send pass.
        try:
            if models.campaign_sending_complete(conn, c["id"]):
                models.update_campaign(conn, c["id"], {"status": "completed"})
                dbmod.safe_commit(conn)
                entry["completed"] = True
                completed.append({"campaign_id": c["id"], "name": c.get("name")})
        except Exception as e:  # pragma: no cover - defensive
            print(f"[worker] complete-check error c{c['id']}: {e}", flush=True)
        per.append(entry)
    if poll:
        try:
            replies.forward_pending(conn)
        except Exception as e:  # forwarding is best effort
            print(f"[worker] reply forward error: {e!r}", flush=True)
    result = {"live": any_live, "campaigns": len(campaigns), "sent": sent,
              "held": held, "per_campaign": per, "followups_drafted": followups,
              "completed": completed, "errors": errors}
    if poll:
        result["inbox"] = inbox_summary or _inbox_counts(None)
    return result


def _loop(interval: int) -> None:
    conn = dbmod.connect()
    print(f"* worker loop every {interval}s (live={mailer.is_live()})", flush=True)
    while True:
        try:
            r = run_once(conn)
            print(f"[worker] {r['sent']} sent across {r['campaigns']} active "
                  f"campaign(s); held={r['held']}", flush=True)
        except Exception as e:  # keep the loop alive across transient errors
            print(f"[worker] error: {e}", flush=True)
        time.sleep(max(5, interval))


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    interval = config.WORKER_INTERVAL
    if "--interval" in argv:
        i = argv.index("--interval")
        try:
            interval = int(argv[i + 1])
        except (IndexError, ValueError):
            pass
    if "--loop" in argv:
        _loop(interval)
        return 0
    # default / --once: a single pass, suitable for cron.
    conn = dbmod.connect()
    print(json.dumps(run_once(conn), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
