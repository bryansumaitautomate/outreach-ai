"""Scheduled-sending worker.

Runs the dispatch pass across ACTIVE campaigns so approved, due messages go
out automatically — follow-ups drip at their scheduled time without a human
clicking send. Each campaign is processed by models.run_send_simulation,
which already enforces every safeguard (approval evidence, recipient binding,
suppression, daily limit, quiet hours, and scheduled_at due-time). In live
mode it sends over SMTP; otherwise it is the labeled simulation.

Only campaigns with status 'active' are processed, so drafting or pausing a
campaign stops the worker from touching it.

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


def run_once(conn, live: bool | None = None) -> dict:
    """Process one dispatch pass for every active campaign. Returns an
    aggregate summary. ``live`` defaults to whether live sending is enabled."""
    if live is None:
        live = mailer.is_live()
    send_fn = mailer.send if live else None
    campaigns = [c for c in models.list_campaigns(conn)
                 if c.get("status") == "active"]
    sent = 0
    held: dict[str, int] = {}
    per = []
    for c in campaigns:
        r = models.run_send_simulation(conn, c["id"], send_fn=send_fn)
        sent += r["sent"]
        for k, v in r["held"].items():
            held[k] = held.get(k, 0) + v
        per.append({"campaign_id": c["id"], "name": c.get("name"),
                    "sent": r["sent"]})
    return {"live": bool(live), "campaigns": len(campaigns), "sent": sent,
            "held": held, "per_campaign": per}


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
