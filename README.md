# Outreach

A cold-email outreach app: find companies, organise contacts, draft sequences
(by template or AI), approve every email, and send from your own mailbox or
domain. **Nova**, the built-in assistant, can do most of it from chat.
It asks for a click before it deletes, suppresses or sends anything.

It is an independent, clean-room project; see
[docs/PROVENANCE.md](docs/PROVENANCE.md). Contributors and coding agents should
start with [AGENTS.md](AGENTS.md).

## Run locally

```bash
python3 run.py            # http://127.0.0.1:8765
```

Local use needs only Python 3.10+; data is kept in SQLite at `data/outreach.db`.
An empty database is filled with synthetic sample data; existing data is never
overwritten. Set `OUTREACH_DB` or `OUTREACH_PORT` to change the path or port.

`pip install -r requirements.txt` adds the optional parts: `psycopg` (Postgres),
`cryptography` (required to connect a mailbox, email provider or AI key) and
`dnspython` (mail-server checks).

## Features

- **Prospecting:** company search on OpenStreetMap, contact lookup from company
  websites, CSV import and export, contact lists.
- **Campaigns:** multi-step sequences with `{{token}}` templates and follow-ups,
  each with its own daily limit, time zone and quiet hours.
- **Review:** approve, reject, restore or delete drafts, one at a time or in bulk.
- **Sending:** through Resend or Postmark, or any SMTP mailbox (including
  SendGrid, SES, Mailgun and others). Guided domain setup checks SPF, DKIM,
  DMARC and MX.
- **Replies and bounces:** read from a connected IMAP mailbox. A reply stops the
  follow-ups; a hard bounce blocks the address.
- **AI:** each member brings their own key. AI drafts still need approval.
- **Workspaces:** each member's data is private; owners can add other members.

## Sending safeguards

- Nothing sends without approval of that exact wording and recipient. Editing a
  draft clears its approval.
- Opt-outs, bounces, quiet hours and daily limits are checked on every pass, and
  live emails carry an unsubscribe link (only if `OUTREACH_PUBLIC_URL` is set).
- Hosted, approved email waits until a sender is connected. Running locally with
  no sender, a pass is a labelled simulation and nothing is transmitted.

## Hosting

Production runs on Vercel with Postgres (Supabase). Pushing `main` deploys. See
[docs/DEPLOY.md](docs/DEPLOY.md) for hosting options. Main settings:

| Variable | Purpose |
|---|---|
| `OUTREACH_PG_DSN` | Postgres connection. Without it, Vercel storage is temporary |
| `OUTREACH_SECRET_KEY` | Signs unsubscribe links |
| `OUTREACH_CRED_KEY` | Encrypts saved credentials; changing it means reconnecting them |
| `OUTREACH_PUBLIC_URL` | The site's address. **Without it, emails have no unsubscribe link** |
| `OUTREACH_WORKER_TOKEN` | Turns on `POST /api/worker/run` |
| `OUTREACH_OPEN_SIGNUP` | `1` lets anyone register (the default on Vercel); `0` is invite-only |

Scheduled sending needs something to call `POST /api/worker/run` regularly with
the token in an `X-Worker-Token` header; `ops/n8n` has a workflow for that. On an
always-on server, use `python3 -m outreach.worker --loop` instead.

## Test

```bash
python3 -W ignore -m unittest discover -s tests      # SQLite
OUTREACH_TEST_PG="host=127.0.0.1 port=5432 user=postgres" \
    python3 tests/pg_suite.py                        # the same tests on Postgres
```

The Postgres run needs a scratch server; never point it at real data.

## Known limits

- Replies are read only over IMAP, so a Resend-only setup won't detect them.
- An email address marked valid can still bounce; no check guarantees delivery.

## Provenance (summary)

Original code throughout. Layout inspiration was taken from the general
structure of common CRM dashboards (metric row, pipeline panel, records
table, activity rail); no Tabler code, ApexCharts output, or other
third-party assets were copied or embedded, and no legal clearance is
claimed or implied. Full statement: [docs/PROVENANCE.md](docs/PROVENANCE.md).

This project is not licensed for distribution yet; licensing decisions
belong to the owner. Third-party licenses would need review before any
redistribution.
