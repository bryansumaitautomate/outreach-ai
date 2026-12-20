# Deploying Outreach

Outreach was built as a **local-first, loopback-only** tool. It can also be
hosted for review, with one important caveat about data durability. Read the
whole of the "Vercel" section before sharing a link.

## Local (the default, unchanged)

```bash
python3 run.py            # http://127.0.0.1:8765, loopback only
```

Nothing below changes this. Hosted behavior is **off** unless
`OUTREACH_PUBLIC` is set.

## Hosted mode (what changes)

Set `OUTREACH_PUBLIC=1` and the server:

- accepts the deploy's real `Host` (instead of only loopback). Optionally
  pin it with `OUTREACH_ALLOWED_HOSTS=yourapp.vercel.app` (comma-separated).
- enforces the CSRF guard as a strict **same-origin** check (a state-changing
  request's `Origin` host must equal the request `Host`). Cross-site posts
  are still refused.
- marks the session cookie `Secure` (the platform terminates TLS).

Everything else — the membership gate, approval-by-default, suppression /
quiet-hours / daily-limit safeguards, simulation-only dispatch — is identical
to local.

## Vercel

The repo is Vercel-ready: `vercel.json` routes every request to a Python
serverless function (`api/index.py`) that wraps the same request handler the
local server uses. No third-party packages (`requirements.txt` is
intentionally empty).

```bash
npm i -g vercel        # if you don't have the CLI
vercel                 # first run links/creates the project
vercel --prod          # production deploy
```

`api/index.py` sets `OUTREACH_PUBLIC=1` and `OUTREACH_DB=/tmp/outreach.db`
automatically, and seeds the synthetic demo data on first boot of each
instance.

### ⚠️ Data is NOT durable on Vercel (read this)

Vercel's filesystem is **read-only except `/tmp`**, and `/tmp` is
**ephemeral**: it is per-instance, wiped on cold start, and not shared
between concurrent instances. Consequences:

- A reviewer can create an account and click through the app **within one
  warm instance**, and it works.
- On a cold start (after idle, a redeploy, or a second concurrent instance),
  the database resets to fresh demo data — **the account and any entered
  data are gone, and an existing session may stop validating.**

This is acceptable for "let him check it out," **not** for anything you want
to keep. It is a property of serverless storage, not a bug in the app.

### Making it durable (next step)

For persistence (and multi-user hosting), move the data layer off local
SQLite to a hosted database — e.g. **Supabase Postgres**. That is a backend
port (SQLite → Postgres dialect across `db.py`, `models.py`, `auth.py`,
`migrations.py`) and is tracked in `docs/BACKLOG.md`. Once a hosted DB is in
place, sessions and data persist across instances and the app is genuinely
multi-user-ready.

## Persistent-process hosts (Render / Railway / Fly.io)

If durability matters more than using Vercel specifically, a host that runs a
long-lived process is a better fit — the app runs almost unchanged and SQLite
on a persistent volume just works:

```bash
OUTREACH_PUBLIC=1 OUTREACH_HOST=0.0.0.0 OUTREACH_PORT=$PORT python3 run.py
```

Point the platform at that start command, attach a disk for `data/`, and set
`OUTREACH_ALLOWED_HOSTS` to the service domain.
