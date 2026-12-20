# Outreach — local-first sales outreach workspace

A self-contained sales-outreach application built entirely on the Python
standard library, SQLite, and a vanilla-JS single-page UI. **Zero
dependencies** — nothing to install beyond Python 3.10+.

It is an independent, clean-room project: no third-party application code,
CSS, charts, icons, illustrations, or data were copied. See
[docs/PROVENANCE.md](docs/PROVENANCE.md) for the origin statement and
[docs/ROADMAP.md](docs/ROADMAP.md) for what is not built yet.

## Run

```bash
python3 run.py            # serves http://127.0.0.1:8765 (loopback only)
```

- The first run loads a **synthetic** sample dataset — but only if the
  database is completely empty. Existing data is never deleted or
  overwritten (enforced transactionally; tested).
- The database lives at `data/outreach.db` (gitignored). Override with
  `OUTREACH_DB=/path/to/db`, port with `OUTREACH_PORT`.
- The server binds to `127.0.0.1` only. It validates `Host`/`Origin`
  headers against the actual loopback address and bound port.
- **Membership login:** all data endpoints require a signed-in member. On
  a fresh database the UI offers to create the first account; further
  members are added via the API while signed in (`POST /api/auth/register`).
- **Hosting:** loopback-only is the default. A hosted mode
  (`OUTREACH_PUBLIC=1`) relaxes the Host check and switches the CSRF guard
  to strict same-origin; the repo is Vercel-ready (`vercel.json`,
  `api/index.py`). Note that Vercel storage is ephemeral — durable hosting
  needs a hosted database. See [docs/DEPLOY.md](docs/DEPLOY.md).

## Test

```bash
python3 -m unittest discover -s tests
```

160 tests, all local and synthetic: personalization tokens, email syntax
checks, quiet-hours/daily-limit/suppression safeguards, timezone + DST
schedule resolution (spring-forward gap and fall-back fold policy, plus
in-zone quiet hours), offer previews (read-only render, token health),
CSV import limits
and duplicate handling (single-transaction imports), CSV formula-injection
sanitization, seed atomicity
(failure injection, concurrency, failed-lock retry, nesting rejection),
schema migrations without data loss (and without fabricating approval
evidence), the evidence-bound approval state model (revision/recipient
binding, stale-review refusal, legacy fail-closed rows, recipient-change
holds, conditional skip/bounce/reply transitions, race-resistant
simulation marking), membership auth (scrypt hashing, session lifecycle,
login lockout, 401 gating), member management (list/add/remove/unlock,
self and last-member guards), per-member audit attribution,
sending-domain validation, record
templates and campaign sender sanity checks, and end-to-end server
security (path traversal, Host/Origin,
body limits, stored-XSS-as-data). Fixture databases are created in
exclusive `mkdtemp` directories inside the workspace and removed on
teardown; nothing outside is touched.

## Implemented (v0.1 vertical slice)

- **Prospecting lists** — companies with signal tags; search + industry/signal filters.
- **Contacts** — CRUD, company links, syntax-only email checks with visible labels.
- **CSV import/export** — header synonyms, created-vs-updated duplicate
  reporting, row/field limits, formula-injection-safe export (leading
  `=` `+` `-` `@` escaped with `'`).
- **Campaigns** — editable multi-step sequences with `{{token}}`
  templates; missing tokens fall back to neutral text and flag the draft
  for review.
- **Review queue** — approval-by-default: drafts start in "needs
  approval"; per-draft edit/approve/schedule/skip. Approval binds to the
  content revision AND recipient the reviewer saw; editing clears
  approval (changed content never inherits it); stale reviews get a 409
  refresh prompt; legacy/evidence-less rows are held fail-closed until
  re-approved.
- **Safeguards** — suppression list (email or domain) enforced at
  generation and dispatch; quiet hours (judged in the campaign's stored
  IANA timezone); per-campaign daily limits;
  bounce handling bound to the dispatched recipient, atomic with its
  suppression and same-recipient sibling skips; a recipient change after
  approval holds dispatch. Enforced on every dispatch pass.
- **Simulated dispatch** — clearly labeled pass that runs the full safety
  pipeline and updates statuses locally.
- **Dashboard** — metric row, message pipeline, 14-day activity bars,
  upcoming meetings, recent activity — all from local data only.
- **Sending domain** — save your email/sending domains; SPF/DKIM/DMARC
  record templates and a manual checklist. Guidance only: no DNS lookups,
  nothing verified (labeled as such in the UI).
- **Membership login** — member accounts with scrypt-hashed passwords,
  HttpOnly SameSite=Strict session cookies (DB stores only token hashes),
  login throttling (5 failures → 15-minute lock), and a session gate on
  every data endpoint. First account is created open; later members are
  added by signed-in members. Single-machine membership — not a hardened
  multi-tenant identity system.
- **Usability** — responsive dark UI, keyboard-focus states, empty states,
  inline disclaimers; icons and charts are original inline SVG.

## Honest limits (labeled in the UI too)

- **No email is sent.** "Simulate send" runs the safety pipeline locally
  and marks eligible approved messages as `sent*`. Nothing leaves the
  machine; "sent" counts are not comparable to real campaign results.
- **Scheduling is zone-aware but still simulation-only.** Each campaign
  stores an explicit IANA timezone; a schedule time is resolved against
  it to an absolute UTC instant with a defined DST policy (spring-forward
  gaps shift forward past the transition, ambiguous fall-back times take
  the later instant) and quiet hours are judged in that zone. But no
  scheduler process runs: schedules are honored only during an explicit,
  labeled simulate-send pass. Real (opt-in, approval-gated) dispatch is
  still unbuilt — see roadmap.
- **Email checks are syntax-only** (format, role-account, disposable-domain
  heuristics). **Deliverability is not verified** — no DNS/MX/SMTP probing
  exists in this build. `valid*` means "syntactically valid".
- **All sample data is synthetic.** Invented companies/contacts; emails use
  reserved `.example` domains that cannot route anywhere.
- Metrics reflect only local data; rates divide by simulated sends.

## Remaining work

See [docs/ROADMAP.md](docs/ROADMAP.md). Highlights: signal ingestion,
deliverability checks (DNS/MX — including verifying the SPF/DKIM/DMARC
records this app can now template), reply detection, real (opt-in,
approval-gated) dispatch, a member-management UI, integrations. None of
these are stubbed to look live; unbuilt features are labeled as unbuilt.

## Provenance (summary)

Original code throughout. Layout inspiration was taken from the general
structure of common CRM dashboards (metric row, pipeline panel, records
table, activity rail); no Tabler code, ApexCharts output, or other
third-party assets were copied or embedded, and no legal clearance is
claimed or implied. Full statement: [docs/PROVENANCE.md](docs/PROVENANCE.md).

This project is not licensed for distribution yet; licensing decisions
belong to the owner. Third-party licenses would need review before any
redistribution.
