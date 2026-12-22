# n8n — scheduled sending worker

This folder holds an importable n8n workflow that drives Outreach's **sending
worker** on a schedule. Once set up, approved emails in **Active** campaigns go
out automatically — paced, within quiet hours, with follow-ups — without you
clicking anything.

## How the pieces connect

```
 You, in the app                         n8n (the scheduler)
 ───────────────                         ───────────────────
 1. Connect a mailbox  (My Mailbox)
 2. Add contacts / lists
 3. Create a campaign + sequence
 4. Generate drafts
 5. Review → Approve        ┐
 6. Campaign → Activate     │
                            ▼
                  approved + active + due
                            │
                            ▼           every 15 min:  POST /api/worker/run
                     ┌──────────────────────────────────────────┐
                     │  n8n Schedule Trigger → HTTP Request node   │
                     │  header  X-Worker-Token: <your token>       │
                     └──────────────────────────────────────────┘
                            │
                            ▼
                  worker sends approved, due emails
                  (pacing, quiet hours, follow-ups, reply polling)
```

The worker **never** sends anything you haven't approved, and only touches
campaigns whose status is **Active**. Pausing a campaign stops it; the approval
gate is never bypassed.

## The endpoint

- **URL:** `https://outreach-ai.vercel.app/api/worker/run`
- **Method:** `POST` (GET also works)
- **Auth:** header `X-Worker-Token: <OUTREACH_WORKER_TOKEN>`
  (also accepts `Authorization: Bearer <token>` or `?token=<token>`)
- **Response:** JSON summary of the pass, e.g.
  `{ "sent": 3, "held": {...}, "polled": 1, ... }`
- It is already enabled on production (the `OUTREACH_WORKER_TOKEN` env var is set
  in Vercel). The token value lives in **Vercel → Project → Settings →
  Environment Variables → `OUTREACH_WORKER_TOKEN`**. Copy it from there; never
  paste it into code or commit it.

## Setup (once)

1. **Create the credential** in n8n so the token stays out of the workflow file:
   - n8n → **Credentials** → **New** → **Header Auth**.
   - **Name:** `Outreach Worker Token`  (must match exactly — the workflow
     references it by this name).
   - **Header Name:** `X-Worker-Token`
   - **Header Value:** paste the `OUTREACH_WORKER_TOKEN` value from Vercel.
   - Save.

2. **Import the workflow:**
   - n8n → **Workflows** → **Import from File** → choose
     `ops/n8n/outreach-worker.json`.
   - Open the **Run worker pass** node and confirm its credential is set to
     *Outreach Worker Token* (it should auto-match by name).

3. **Test it** before scheduling:
   - Click **Test workflow**. The HTTP node should return `200` with a JSON
     body. A `403` means the token header is wrong; a `404` means the env var
     isn't set in Vercel.

4. **Turn it on:** toggle the workflow **Active** (top-right). It now runs every
   15 minutes. Adjust the cadence in the **Every 15 minutes** node (e.g. a cron
   expression for business-hours-only).

## Notes

- Pacing lives in the app, not n8n: per-sender per-pass batch and a per-day cap
  are enforced by the worker, so running more often than needed is harmless —
  it just sends what's due, then stops.
- The worker runs one pass across **all** active campaigns each call.
- Quiet hours: if a message isn't due yet, the worker leaves it; the next pass
  that falls inside the window sends it.
- Self-hosting n8n? The endpoint is public (token-gated), so n8n Cloud or a
  local n8n both work — no network path into Vercel is needed.
