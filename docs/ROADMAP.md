# Roadmap

What works today, what is deliberately not built, and the order the
remaining capability is planned in. Nothing listed under "Not built" is
stubbed to look live; the UI labels simulations and syntax-only checks
explicitly.

## Working now (v0.1 vertical slice)

- **Prospecting lists** — companies with signal tags, search, and
  industry/signal filters.
- **Contacts** — CRUD, company linking, syntax-only email checks with
  visible labels (`valid*` = syntactically valid; deliverability NOT
  verified).
- **CSV import/export** — header synonyms, created-vs-updated duplicate
  reporting, row (5,000) and field (500 char) limits with per-row
  rejection, formula-injection-safe export (leading `=` `+` `@` escaped
  with `'`; plain negative numbers preserved).
- **Campaigns** — editable multi-step sequences with `{{token}}`
  templates; missing tokens fall back to neutral text, are captured in
  `token_notes`, and flag the draft in review.
- **Approval model (evidence-bound)** — approval-by-default. Approving
  binds to the content revision AND the recipient address the reviewer
  saw (`messages.approved_at`, `approved_recipient`, `revision`).
  Editing a draft clears approval and requires re-approval. Stale
  reviews are refused with HTTP 409 + refresh prompt. Legacy/evidence-
  less rows (including blank or whitespace evidence) are held
  fail-closed until a human re-approves; no migration fabricates
  evidence.
- **Review queue** — needs-approval and approved-awaiting-dispatch
  sections; per-draft edit / (re-)approve / schedule / skip, all
  revision-bound. Distinct labels for evidence holds, recipient-change
  holds, future schedules, and suppression.
- **Timezone-aware scheduling** — each campaign stores an explicit IANA
  zone (default `UTC`). A schedule time is resolved against that zone to
  an absolute UTC instant under a defined DST policy (spring-forward gaps
  shift forward past the transition; ambiguous fall-back times take the
  later instant), and quiet hours are judged in the campaign's zone.
  Dispatch compares absolute instants (DST-safe). Legacy naive schedules
  predate the stored zone and are held fail-closed — never guessed a
  zone. Still simulation-only: see "Planned order" for real dispatch.
- **Safeguards** — suppression list (email or domain) enforced at
  generation AND dispatch; per-campaign quiet hours; daily limits;
  bounce handling bound to the dispatched recipient, atomic with the
  suppression and same-recipient sibling skips; recipient change after
  approval holds dispatch.
- **Simulated dispatch** — one atomic pass per campaign: config read
  inside the transaction, candidates snapshotted with evidence, each
  send re-verified by a conditional UPDATE (stale state can never be
  marked sent). Clearly labeled simulation; nothing leaves the machine.
- **Dashboard** — metric row, message pipeline, 14-day activity bars,
  upcoming meetings, recent activity; local data only.
- **Sending domain** — save email/sending domains (syntax-validated);
  SPF/DKIM/DMARC record templates and a manual checklist. Guidance only:
  NO DNS lookups, nothing verified — labeled in the UI.
- **Membership login** — member accounts (scrypt password hashing,
  HttpOnly SameSite=Strict cookies, DB stores token hashes only),
  login throttling, and a session gate on all data endpoints. First
  account is created open; later members added by signed-in members
  (API-only for now — no member-management UI yet).
- **Local server hardening** — loopback-only bind, Host allowlist at the
  bound port, Origin checks for state changes, body-size caps with
  bounded drain, traversal-safe static serving, JSON-only content type.
- **Migrations** — versioned, idempotent, additive-only; existing
  databases upgrade without data loss or fabricated evidence.

## Not built (and how each is labeled in-product)

| Capability | Status in UI |
|---|---|
| Real email sending | "Simulation mode — nothing is sent" chip in the top bar; simulate-send returns "SIMULATION ONLY" |
| Email deliverability checks (DNS/MX/SMTP) | Every email status chip carries an asterisk + tooltip: syntax-only, deliverability not verified |
| Scheduled jobs / background sending | No scheduler runs; dispatch is an explicit button |
| Background sending from a schedule | No scheduler process runs; schedules are honored only during an explicit, labeled simulate-send pass |
| Signal ingestion (job posts, funding, hiring feeds) | Signals are hand-entered tags on companies |
| Contact enrichment / discovery | Not present; contacts are entered or imported |
| Reply detection (IMAP) | Replies are a manual action on sent messages |
| DNS record verification (SPF/DKIM/DMARC lookups) | Sending-domain page templates records and says plainly that nothing is checked; verification arrives with deliverability checks below |
| Member-management UI | Members are added via the API by signed-in members; no list/remove UI yet |
| Integrations (calendar, CRM) | Not present |

## Planned order

1. **Timezone + DST policy for scheduling.** ✅ Done — see "Timezone-aware
    scheduling" under "Working now". Campaigns store an explicit zone;
    schedules resolve to absolute UTC instants with a defined gap/fold
    policy; quiet hours are evaluated in-zone. The scheduler stays
    simulation-only until real dispatch (#3) lands.
2. **Deliverability checks (opt-in, networked).** DNS/MX lookups behind
    an explicit user consent gate, results cached locally — including
    verifying the SPF/DKIM/DMARC records the sending-domain page
    currently only templates. This is the first feature that requires
    network access; it must remain optional and off by default.
3. **Real dispatch (opt-in, approval-gated, dry-run default).** SMTP
    provider integration behind the SAME evidence-bound approval gate
    and safeguards; a dry-run mode that renders everything a real send
    would do. No automatic sending of any kind — approval stays
    mandatory.
4. **Member-management UI.** List/remove members, reset locks — the API
    surface already exists.
5. **Reply detection.** Local IMAP polling to flip sent → replied;
    suppressions on unsubscribe headers.
6. **Signal ingestion.** Scheduled local fetch from user-configured
    sources; scoring into the existing signal tags.
7. **Integrations.** Calendar sync for meetings; CRM export.

## Non-goals

- Scraping or purchasing contact data inside the app; compliance with
  anti-spam and privacy law (CAN-SPAM, GDPR, etc.) remains the
  operator's responsibility.
- Automatic sending of any kind — approval-before-dispatch is a
  permanent design invariant of this codebase.
- Multi-tenant or internet-facing deployment of the membership system as
  it stands: auth is single-machine membership for the loopback tool
  (scrypt hashes, cookie sessions, login throttle). Hardening for
  hostile networks — rate limiting per IP, password reset flows, 2FA,
  TLS — is deliberately out of scope until the deployment story exists.
